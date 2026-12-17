// ShaderLab D3D12 compute runner.
//
// A small, single-purpose native worker. It is launched by the Python
// orchestrator inside a Windows Job Object (timeout + memory limit) and never
// executes anything except the DXIL container it is given.
//
// Subcommands (all write one JSON document to --out, or stdout):
//   list-adapters [--caps sel,sel|all]    enumerate DXGI adapters (read-only); a D3D12 device is
//                                         created (capability query) only for the listed selectors
//   validate --validator <dll> --in <dxil> --out-container <file>
//                                         run IDxcValidator, sign on success
//   bindings --in <dxil>                  report the UAV declarations read from a DXIL container
//                                         (no device is created)
//   run --job <job.txt>                   execute one compute job
//
// Job file format ("shaderlab-job 1", one directive per line):
//   shader <path-to-signed-dxil>          (path is the rest of the line)
//   adapter hw:<n> | warp
//   expect_pci <dddd:bb:dd.f>             (optional) refuse to run unless the adapter has this PCI address
//   groups <x> <y> <z>
//   iterations <n>
//   timeout_ms <n>
//   constants <u32> <u32> ...             (optional; bound as b0 root constants)
//   uav <slot> <bytes> <readback 0|1> zero
//   uav <slot> <bytes> <readback 0|1> file <path>
//
// Every UAV is a buffer bound through one descriptor table covering u0..u7,
// space0. Its view matches the shader's declaration, read from the container
// itself (see "DXIL binding analysis"): a raw view for RWByteAddressBuffer, a
// structured view with the declared stride for RWStructuredBuffer<T>. Each
// view covers exactly the buffer, so out-of-range reads return 0 and
// out-of-range writes are dropped. Slots the job leaves empty hold null
// descriptors.
// Each iteration re-uploads the initial buffer contents, so iterations are
// independent and their output hashes must agree for a deterministic shader.

#include <windows.h>
#include <winternl.h>
#include <d3d12.h>
#include <dxgi1_6.h>
#include <d3dkmthk.h>
#include <dxcapi.h>
#include <wrl/client.h>

#include <algorithm>
#include <cctype>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iterator>
#include <map>
#include <sstream>
#include <string>
#include <unordered_map>
#include <vector>

using Microsoft::WRL::ComPtr;

namespace {

constexpr const char* kVersion = "0.3.0";
constexpr UINT kMaxUavs = 8;
constexpr uint64_t kMaxUavBytes = 64ull * 1024 * 1024;
constexpr UINT kMaxIterations = 1000;
constexpr UINT kMaxConstants = 16;
constexpr UINT kMaxGroupsPerDim = 65535;

// ---------------------------------------------------------------- JSON utils

std::string JsonEscape(const std::string& in) {
  std::string out;
  out.reserve(in.size() + 8);
  for (unsigned char c : in) {
    switch (c) {
      case '"': out += "\\\""; break;
      case '\\': out += "\\\\"; break;
      case '\n': out += "\\n"; break;
      case '\r': out += "\\r"; break;
      case '\t': out += "\\t"; break;
      default:
        if (c < 0x20) {
          char buf[8];
          std::snprintf(buf, sizeof(buf), "\\u%04x", c);
          out += buf;
        } else {
          out += static_cast<char>(c);
        }
    }
  }
  return out;
}

std::string Q(const std::string& s) { return "\"" + JsonEscape(s) + "\""; }

std::string Narrow(const wchar_t* w) {
  if (!w || !*w) return std::string();
  int n = WideCharToMultiByte(CP_UTF8, 0, w, -1, nullptr, 0, nullptr, nullptr);
  std::string s(static_cast<size_t>(n > 0 ? n - 1 : 0), '\0');
  if (n > 1) WideCharToMultiByte(CP_UTF8, 0, w, -1, s.data(), n, nullptr, nullptr);
  return s;
}

std::wstring Widen(const std::string& s) {
  if (s.empty()) return std::wstring();
  int n = MultiByteToWideChar(CP_UTF8, 0, s.c_str(), -1, nullptr, 0);
  std::wstring w(static_cast<size_t>(n > 0 ? n - 1 : 0), L'\0');
  if (n > 1) MultiByteToWideChar(CP_UTF8, 0, s.c_str(), -1, w.data(), n);
  return w;
}

std::string Hex32(uint32_t v) {
  char buf[16];
  std::snprintf(buf, sizeof(buf), "0x%08x", v);
  return buf;
}

std::string Hex64(uint64_t v) {
  char buf[24];
  std::snprintf(buf, sizeof(buf), "%016llx", static_cast<unsigned long long>(v));
  return buf;
}

uint64_t Fnv1a64(const uint8_t* p, size_t n) {
  uint64_t h = 1469598103934665603ull;
  for (size_t i = 0; i < n; ++i) {
    h ^= p[i];
    h *= 1099511628211ull;
  }
  return h;
}

bool WriteFileBytes(const std::string& path, const void* data, size_t n) {
  std::ofstream f(Widen(path), std::ios::binary | std::ios::trunc);
  if (!f) return false;
  f.write(static_cast<const char*>(data), static_cast<std::streamsize>(n));
  return static_cast<bool>(f);
}

bool ReadFileBytes(const std::string& path, std::vector<uint8_t>* out) {
  std::ifstream f(Widen(path), std::ios::binary);
  if (!f) return false;
  f.seekg(0, std::ios::end);
  std::streamoff size = f.tellg();
  if (size < 0) return false;
  f.seekg(0, std::ios::beg);
  out->resize(static_cast<size_t>(size));
  if (size > 0) f.read(reinterpret_cast<char*>(out->data()), size);
  return static_cast<bool>(f) || size == 0;
}

std::string DirName(const std::string& path) {
  size_t p = path.find_last_of("\\/");
  return p == std::string::npos ? std::string(".") : path.substr(0, p);
}

// Emit a JSON document either to a file or to stdout.
int Emit(const std::string& out_path, const std::string& json, int code) {
  if (out_path.empty()) {
    std::fwrite(json.data(), 1, json.size(), stdout);
    std::fputc('\n', stdout);
  } else if (!WriteFileBytes(out_path, json.data(), json.size())) {
    std::fprintf(stderr, "failed to write %s\n", out_path.c_str());
    return 3;
  }
  return code;
}

std::string ErrorDoc(const char* schema, const std::string& stage, HRESULT hr,
                     const std::string& message, const std::string& extra = "") {
  std::ostringstream o;
  o << "{\"schema\":" << Q(schema) << ",\"runner_version\":" << Q(kVersion)
    << ",\"status\":\"error\",\"error\":{\"stage\":" << Q(stage)
    << ",\"hresult\":" << Q(Hex32(static_cast<uint32_t>(hr)))
    << ",\"message\":" << Q(message) << "}";
  if (!extra.empty()) o << "," << extra;
  o << "}";
  return o.str();
}

// ------------------------------------------------------------- adapter info

struct AdapterInfo {
  std::string selector;
  std::string description;
  UINT vendor_id = 0, device_id = 0, subsys_id = 0, revision = 0;
  uint64_t dedicated_video_memory = 0, shared_system_memory = 0;
  LUID luid{};
  bool software = false;
  std::string driver_version;
  bool has_pci = false;
  UINT pci_bus = 0, pci_device = 0, pci_function = 0;
};

AdapterInfo Describe(IDXGIAdapter1* adapter, const std::string& selector) {
  AdapterInfo info;
  info.selector = selector;
  DXGI_ADAPTER_DESC1 d{};
  adapter->GetDesc1(&d);
  info.description = Narrow(d.Description);
  info.vendor_id = d.VendorId;
  info.device_id = d.DeviceId;
  info.subsys_id = d.SubSysId;
  info.revision = d.Revision;
  info.dedicated_video_memory = d.DedicatedVideoMemory;
  info.shared_system_memory = d.SharedSystemMemory;
  info.luid = d.AdapterLuid;
  info.software = (d.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) != 0;

  LARGE_INTEGER umd{};
  if (SUCCEEDED(adapter->CheckInterfaceSupport(__uuidof(IDXGIDevice), &umd))) {
    char buf[64];
    std::snprintf(buf, sizeof(buf), "%u.%u.%u.%u", HIWORD(umd.HighPart), LOWORD(umd.HighPart),
                  HIWORD(umd.LowPart), LOWORD(umd.LowPart));
    info.driver_version = buf;
  }

  D3DKMT_OPENADAPTERFROMLUID open{};
  open.AdapterLuid = d.AdapterLuid;
  if (D3DKMTOpenAdapterFromLuid(&open) == 0) {
    D3DKMT_ADAPTERADDRESS addr{};
    D3DKMT_QUERYADAPTERINFO q{};
    q.hAdapter = open.hAdapter;
    q.Type = KMTQAITYPE_ADAPTERADDRESS;
    q.pPrivateDriverData = &addr;
    q.PrivateDriverDataSize = sizeof(addr);
    if (D3DKMTQueryAdapterInfo(&q) == 0 && addr.BusNumber != 0xFFFFFFFFu) {
      info.has_pci = true;
      info.pci_bus = addr.BusNumber;
      info.pci_device = addr.DeviceNumber;
      info.pci_function = addr.FunctionNumber;
    }
    D3DKMT_CLOSEADAPTER close{};
    close.hAdapter = open.hAdapter;
    D3DKMTCloseAdapter(&close);
  }
  return info;
}

std::string PciString(const AdapterInfo& a) {
  if (!a.has_pci) return std::string();
  char pci[32];
  std::snprintf(pci, sizeof(pci), "%04x:%02x:%02x.%x", 0u, a.pci_bus, a.pci_device, a.pci_function);
  return pci;
}

std::string AdapterJson(const AdapterInfo& a) {
  std::ostringstream o;
  char luid[40];
  std::snprintf(luid, sizeof(luid), "%08lx:%08lx", static_cast<unsigned long>(a.luid.HighPart),
                static_cast<unsigned long>(a.luid.LowPart));
  o << "{\"selector\":" << Q(a.selector) << ",\"description\":" << Q(a.description)
    << ",\"vendor_id\":" << Q(Hex32(a.vendor_id)) << ",\"device_id\":" << Q(Hex32(a.device_id))
    << ",\"subsys_id\":" << Q(Hex32(a.subsys_id)) << ",\"revision\":" << a.revision
    << ",\"dedicated_video_memory\":" << a.dedicated_video_memory
    << ",\"shared_system_memory\":" << a.shared_system_memory << ",\"luid\":" << Q(luid)
    << ",\"software\":" << (a.software ? "true" : "false")
    << ",\"driver_version\":" << Q(a.driver_version) << ",\"pci\":";
  if (a.has_pci) {
    o << Q(PciString(a));
  } else {
    o << "null";
  }
  o << "}";
  return o.str();
}

// Hardware adapters in DXGI order, excluding software adapters.
std::vector<ComPtr<IDXGIAdapter1>> HardwareAdapters(IDXGIFactory4* factory) {
  std::vector<ComPtr<IDXGIAdapter1>> out;
  ComPtr<IDXGIAdapter1> a;
  for (UINT i = 0; factory->EnumAdapters1(i, &a) != DXGI_ERROR_NOT_FOUND; ++i) {
    DXGI_ADAPTER_DESC1 d{};
    a->GetDesc1(&d);
    if (!(d.Flags & DXGI_ADAPTER_FLAG_SOFTWARE)) out.push_back(a);
    a.Reset();
  }
  return out;
}

std::string DeviceCapsJson(ID3D12Device* device) {
  std::ostringstream o;
  static const D3D_FEATURE_LEVEL levels[] = {D3D_FEATURE_LEVEL_12_2, D3D_FEATURE_LEVEL_12_1,
                                             D3D_FEATURE_LEVEL_12_0, D3D_FEATURE_LEVEL_11_1,
                                             D3D_FEATURE_LEVEL_11_0};
  D3D12_FEATURE_DATA_FEATURE_LEVELS fl{};
  fl.NumFeatureLevels = static_cast<UINT>(std::size(levels));
  fl.pFeatureLevelsRequested = levels;
  std::string fl_str = "unknown";
  if (SUCCEEDED(device->CheckFeatureSupport(D3D12_FEATURE_FEATURE_LEVELS, &fl, sizeof(fl)))) {
    char buf[16];
    std::snprintf(buf, sizeof(buf), "%u_%u", (fl.MaxSupportedFeatureLevel >> 12) & 0xfu,
                  (fl.MaxSupportedFeatureLevel >> 8) & 0xfu);
    fl_str = buf;
  }
  std::string sm_str = "unknown";
  for (int v = 0x69; v >= 0x60; --v) {
    D3D12_FEATURE_DATA_SHADER_MODEL sm{static_cast<D3D_SHADER_MODEL>(v)};
    if (SUCCEEDED(device->CheckFeatureSupport(D3D12_FEATURE_SHADER_MODEL, &sm, sizeof(sm)))) {
      char buf[16];
      std::snprintf(buf, sizeof(buf), "%x_%x", (sm.HighestShaderModel >> 4) & 0xf, sm.HighestShaderModel & 0xf);
      sm_str = buf;
      break;
    }
  }
  D3D12_FEATURE_DATA_D3D12_OPTIONS1 o1{};
  bool have_o1 = SUCCEEDED(device->CheckFeatureSupport(D3D12_FEATURE_D3D12_OPTIONS1, &o1, sizeof(o1)));
  D3D12_FEATURE_DATA_D3D12_OPTIONS4 o4{};
  bool have_o4 = SUCCEEDED(device->CheckFeatureSupport(D3D12_FEATURE_D3D12_OPTIONS4, &o4, sizeof(o4)));
  D3D12_FEATURE_DATA_D3D12_OPTIONS d0{};
  bool have_d0 = SUCCEEDED(device->CheckFeatureSupport(D3D12_FEATURE_D3D12_OPTIONS, &d0, sizeof(d0)));
  o << "{\"max_feature_level\":" << Q(fl_str) << ",\"highest_shader_model\":" << Q(sm_str);
  if (have_o1) {
    o << ",\"wave_ops\":" << (o1.WaveOps ? "true" : "false")
      << ",\"wave_lane_count_min\":" << o1.WaveLaneCountMin
      << ",\"wave_lane_count_max\":" << o1.WaveLaneCountMax
      << ",\"int64_shader_ops\":" << (o1.Int64ShaderOps ? "true" : "false");
  }
  if (have_o4) o << ",\"native_16bit_shader_ops\":" << (o4.Native16BitShaderOpsSupported ? "true" : "false");
  if (have_d0) o << ",\"double_precision_float_shader_ops\":" << (d0.DoublePrecisionFloatShaderOps ? "true" : "false");
  o << "}";
  return o.str();
}

bool InCapsList(const std::string& caps, const std::string& sel) {
  if (caps == "all") return true;
  std::string item;
  std::istringstream in(caps);
  while (std::getline(in, item, ',')) {
    if (item == sel) return true;
  }
  return false;
}

int CmdListAdapters(const std::string& out_path, const std::string& caps_for) {
  const char* schema = "shaderlab.runner.adapters/1";
  ComPtr<IDXGIFactory4> factory;
  HRESULT hr = CreateDXGIFactory2(0, IID_PPV_ARGS(&factory));
  if (FAILED(hr)) return Emit(out_path, ErrorDoc(schema, "dxgi", hr, "CreateDXGIFactory2 failed"), 2);
  std::ostringstream o;
  o << "{\"schema\":" << Q(schema) << ",\"runner_version\":" << Q(kVersion)
    << ",\"status\":\"ok\",\"adapters\":[";
  auto hw = HardwareAdapters(factory.Get());
  bool first = true;
  auto add = [&](IDXGIAdapter1* a, const std::string& sel) {
    AdapterInfo info = Describe(a, sel);
    std::string caps = "null";
    if (InCapsList(caps_for, sel)) {
      ComPtr<ID3D12Device> dev;
      if (SUCCEEDED(D3D12CreateDevice(a, D3D_FEATURE_LEVEL_11_0, IID_PPV_ARGS(&dev)))) caps = DeviceCapsJson(dev.Get());
    }
    std::string j = AdapterJson(info);
    j.pop_back();
    o << (first ? "" : ",") << j << ",\"d3d12\":" << caps << "}";
    first = false;
  };
  for (size_t i = 0; i < hw.size(); ++i) add(hw[i].Get(), "hw:" + std::to_string(i));
  ComPtr<IDXGIAdapter1> warp;
  if (SUCCEEDED(factory->EnumWarpAdapter(IID_PPV_ARGS(&warp)))) add(warp.Get(), "warp");
  o << "]}";
  return Emit(out_path, o.str(), 0);
}

// ---------------------------------------------------------------- validate

class OwnedBlob final : public IDxcBlob {
 public:
  explicit OwnedBlob(std::vector<uint8_t> d) : data_(std::move(d)) {}
  HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void** ppv) override {
    if (!ppv) return E_POINTER;
    if (riid == __uuidof(IUnknown) || riid == __uuidof(IDxcBlob)) {
      *ppv = static_cast<IDxcBlob*>(this);
      AddRef();
      return S_OK;
    }
    *ppv = nullptr;
    return E_NOINTERFACE;
  }
  ULONG STDMETHODCALLTYPE AddRef() override { return ++ref_; }
  ULONG STDMETHODCALLTYPE Release() override {
    ULONG r = --ref_;
    if (r == 0) delete this;
    return r;
  }
  LPVOID STDMETHODCALLTYPE GetBufferPointer() override { return data_.data(); }
  SIZE_T STDMETHODCALLTYPE GetBufferSize() override { return data_.size(); }
  const std::vector<uint8_t>& bytes() const { return data_; }

 private:
  std::vector<uint8_t> data_;
  ULONG ref_ = 1;
};

int CmdValidate(const std::string& validator_dll, const std::string& in_path,
                const std::string& out_container, const std::string& out_path) {
  const char* schema = "shaderlab.runner.validate/1";
  HMODULE mod = LoadLibraryExW(Widen(validator_dll).c_str(), nullptr,
                               LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32);
  if (!mod) return Emit(out_path, ErrorDoc(schema, "load_validator", HRESULT_FROM_WIN32(GetLastError()), "cannot load " + validator_dll), 2);
  auto create = reinterpret_cast<DxcCreateInstanceProc>(GetProcAddress(mod, "DxcCreateInstance"));
  if (!create) return Emit(out_path, ErrorDoc(schema, "load_validator", E_NOINTERFACE, "DxcCreateInstance not exported"), 2);
  ComPtr<IDxcValidator> validator;
  HRESULT hr = create(CLSID_DxcValidator, IID_PPV_ARGS(&validator));
  if (FAILED(hr)) return Emit(out_path, ErrorDoc(schema, "create_validator", hr, "CLSID_DxcValidator unavailable"), 2);

  std::string version = "unknown", commit;
  ComPtr<IDxcVersionInfo> vi;
  if (SUCCEEDED(validator.As(&vi))) {
    UINT32 major = 0, minor = 0;
    if (SUCCEEDED(vi->GetVersion(&major, &minor))) version = std::to_string(major) + "." + std::to_string(minor);
    ComPtr<IDxcVersionInfo2> vi2;
    if (SUCCEEDED(vi.As(&vi2))) {
      UINT32 count = 0;
      char* hash = nullptr;
      if (SUCCEEDED(vi2->GetCommitInfo(&count, &hash)) && hash) {
        commit = std::to_string(count) + "-" + hash;
        CoTaskMemFree(hash);
      }
    }
  }

  std::vector<uint8_t> bytes;
  if (!ReadFileBytes(in_path, &bytes) || bytes.empty())
    return Emit(out_path, ErrorDoc(schema, "read_input", E_INVALIDARG, "cannot read " + in_path), 2);
  auto* blob = new OwnedBlob(std::move(bytes));
  ComPtr<IDxcOperationResult> result;
  hr = validator->Validate(blob, DxcValidatorFlags_InPlaceEdit, &result);
  if (FAILED(hr) || !result) {
    // The validator itself failed: a tool error, not a verdict on the DXIL.
    blob->Release();
    return Emit(out_path, ErrorDoc(schema, "validate_call", FAILED(hr) ? hr : E_POINTER, "IDxcValidator::Validate failed"), 2);
  }
  HRESULT status = E_FAIL;
  std::string messages;
  if (FAILED(hr = result->GetStatus(&status))) {
    blob->Release();
    return Emit(out_path, ErrorDoc(schema, "validate_call", hr, "IDxcOperationResult::GetStatus failed"), 2);
  }
  {
    ComPtr<IDxcBlobEncoding> err;
    if (SUCCEEDED(result->GetErrorBuffer(&err)) && err && err->GetBufferSize() > 0) {
      messages.assign(static_cast<const char*>(err->GetBufferPointer()), err->GetBufferSize());
      while (!messages.empty() && messages.back() == '\0') messages.pop_back();
    }
  }
  bool valid = SUCCEEDED(status);
  if (valid && !out_container.empty()) {
    if (!WriteFileBytes(out_container, blob->GetBufferPointer(), blob->GetBufferSize())) {
      blob->Release();
      return Emit(out_path, ErrorDoc(schema, "write_output", E_FAIL, "cannot write " + out_container), 2);
    }
  }
  blob->Release();
  std::ostringstream o;
  o << "{\"schema\":" << Q(schema) << ",\"runner_version\":" << Q(kVersion)
    << ",\"status\":\"ok\",\"valid\":" << (valid ? "true" : "false")
    << ",\"validator_hresult\":" << Q(Hex32(static_cast<uint32_t>(status)))
    << ",\"validator_version\":" << Q(version) << ",\"validator_commit\":" << Q(commit)
    << ",\"messages\":" << Q(messages) << "}";
  return Emit(out_path, o.str(), 0);
}

// ---------------------------------------------------- DXIL binding analysis
//
// A descriptor-table UAV must match the shader's declaration: a raw view for
// RWByteAddressBuffer, a structured view with the declared element stride for
// RWStructuredBuffer<T>. The runner reads these declarations from the
// container it executes, never from the job:
//   * PSV0 (pipeline state validation part): register range and class
//     (typed / raw / structured / structured with counter) of every UAV;
//   * the dx.resources metadata of the DXIL part (LLVM 3.7 bitcode): the same,
//     plus the element stride of structured buffers.
// The DXIL validator checks both parts before the runner sees them, and the two
// readings must agree or the run is refused. The reflection part (STAT) is not
// used: the validator does not check it.

enum class UavClass { kTyped, kRaw, kStructured, kStructuredCounter };

struct UavDecl {
  uint32_t space = 0;
  uint32_t lower = 0;
  uint32_t upper = 0;   // inclusive; kUnboundedRange for an unbounded array
  UavClass cls = UavClass::kRaw;
  uint32_t kind = 0;    // DXIL::ResourceKind (metadata only): 10 typed buffer, 11 raw, 12 structured, else texture
  uint32_t stride = 0;  // structured element stride in bytes (metadata only)
};

constexpr uint32_t kUnboundedRange = 0xFFFFFFFFu;
constexpr uint32_t kKindTypedBuffer = 10, kKindRawBuffer = 11, kKindStructuredBuffer = 12;

const char* UavClassName(UavClass c) {
  switch (c) {
    case UavClass::kTyped: return "typed";
    case UavClass::kRaw: return "raw";
    case UavClass::kStructured: return "structured";
    case UavClass::kStructuredCounter: return "structured_counter";
  }
  return "unknown";
}

constexpr uint32_t FourCC(char a, char b, char c, char d) {
  return static_cast<uint32_t>(static_cast<uint8_t>(a)) | (static_cast<uint32_t>(static_cast<uint8_t>(b)) << 8) |
         (static_cast<uint32_t>(static_cast<uint8_t>(c)) << 16) | (static_cast<uint32_t>(static_cast<uint8_t>(d)) << 24);
}

uint32_t LoadU32(const uint8_t* p) {
  uint32_t v;
  std::memcpy(&v, p, sizeof(v));
  return v;
}

// Locate a part of a DXBC/DXIL container; every offset is bounds-checked.
bool FindPart(const std::vector<uint8_t>& c, uint32_t fourcc, const uint8_t** data, uint32_t* size) {
  if (c.size() < 32 || LoadU32(c.data()) != FourCC('D', 'X', 'B', 'C')) return false;
  const uint64_t total = LoadU32(&c[24]);
  const uint32_t parts = LoadU32(&c[28]);
  if (total > c.size() || parts > 256 || 32ull + 4ull * parts > total) return false;
  for (uint32_t i = 0; i < parts; ++i) {
    const uint64_t off = LoadU32(&c[32 + 4 * static_cast<size_t>(i)]);
    if (off + 8 > total) return false;
    const uint32_t sz = LoadU32(&c[static_cast<size_t>(off) + 4]);
    if (off + 8 + sz > total) return false;
    if (LoadU32(&c[static_cast<size_t>(off)]) == fourcc) {
      *data = &c[static_cast<size_t>(off) + 8];
      *size = sz;
      return true;
    }
  }
  return false;
}

// PSV0: uint32 info_size, info, uint32 resource_count, [uint32 bind_size, bind_info * count], ...
// bind_info: ResType, Space, LowerBound, UpperBound (inclusive)[, ResKind, ResFlags].
bool ReadPsvUavs(const uint8_t* d, uint32_t n, std::vector<UavDecl>* out, std::string* err) {
  auto bad = [&](const char* why) {
    *err = std::string("PSV0: ") + why;
    return false;
  };
  if (n < 4) return bad("truncated");
  uint64_t p = 4ull + LoadU32(d);
  if (p + 4 > n) return bad("truncated runtime info");
  const uint32_t count = LoadU32(d + p);
  p += 4;
  if (count == 0) return true;
  if (p + 4 > n) return bad("truncated resource table");
  const uint32_t bind_size = LoadU32(d + p);
  p += 4;
  if (bind_size < 16 || p + static_cast<uint64_t>(count) * bind_size > n) return bad("malformed resource table");
  for (uint32_t i = 0; i < count; ++i) {
    const uint8_t* r = d + p + static_cast<uint64_t>(i) * bind_size;
    UavDecl u;
    switch (LoadU32(r)) {  // PSVResourceType
      case 6: u.cls = UavClass::kTyped; break;
      case 7: u.cls = UavClass::kRaw; break;
      case 8: u.cls = UavClass::kStructured; break;
      case 9: u.cls = UavClass::kStructuredCounter; break;
      default: continue;  // sampler, CBV or SRV
    }
    u.space = LoadU32(r + 4);
    u.lower = LoadU32(r + 8);
    u.upper = LoadU32(r + 12);
    out->push_back(u);
  }
  return true;
}

// Reads LLVM bitstream fields LSB-first; every read is bounds-checked.
class BitReader {
 public:
  BitReader(const uint8_t* p, size_t bytes) : p_(p), bits_(bytes * 8) {}
  size_t pos() const { return pos_; }
  size_t remaining() const { return bits_ - pos_; }
  bool Read(unsigned width, uint64_t* v) {
    if (width > 64 || remaining() < width) return false;
    uint64_t r = 0;
    for (unsigned i = 0; i < width; ++i, ++pos_) r |= static_cast<uint64_t>((p_[pos_ >> 3] >> (pos_ & 7)) & 1u) << i;
    *v = r;
    return true;
  }
  bool Vbr(unsigned width, uint64_t* v) {
    if (width < 2 || width > 32) return false;
    const uint64_t hi = 1ull << (width - 1);
    uint64_t r = 0;
    for (unsigned shift = 0;; shift += width - 1) {
      uint64_t chunk;
      if (shift >= 64 || !Read(width, &chunk)) return false;
      r |= (chunk & (hi - 1)) << shift;
      if (!(chunk & hi)) break;
    }
    *v = r;
    return true;
  }
  bool Align32() { return Seek((pos_ + 31) & ~static_cast<size_t>(31)); }
  bool Seek(size_t bit) {
    if (bit > bits_) return false;
    pos_ = bit;
    return true;
  }

 private:
  const uint8_t* p_;
  size_t bits_;
  size_t pos_ = 0;
};

// Extracts the UAV list of !dx.resources from a DXIL module (LLVM 3.7 bitcode).
// Only the module block, its blockinfo, module-level constants and module-level
// metadata are decoded; every other block (types, functions, symbol tables) is
// skipped by its recorded length.
class DxilResourceReader {
 public:
  bool Read(const uint8_t* bitcode, size_t bytes, std::vector<UavDecl>* out, std::string* err) {
    err_ = err;
    if (bytes < 8 || bitcode[0] != 'B' || bitcode[1] != 'C' || bitcode[2] != 0xC0 || bitcode[3] != 0xDE)
      return Bad("not LLVM bitcode");
    BitReader r(bitcode, bytes);
    r.Seek(32);
    for (bool module_done = false; !module_done;) {
      uint64_t id, bid, width, words;
      if (!r.Read(2, &id) || id != 1) return Bad("no module block");
      if (!r.Vbr(8, &bid) || !r.Vbr(4, &width) || !r.Align32() || !r.Read(32, &words)) return Bad("truncated block header");
      const size_t end = r.pos() + static_cast<size_t>(words) * 32;
      if (end > bytes * 8 || width < 2 || width > 32) return Bad("malformed block header");
      if (bid == kModuleBlock || bid == kBlockInfoBlock) {
        if (!ParseBlock(r, static_cast<unsigned>(bid), static_cast<unsigned>(width), end, 1)) return false;
        module_done = bid == kModuleBlock;
      } else if (!r.Seek(end)) {
        return Bad("truncated block");
      }
    }
    return Extract(out);
  }

 private:
  static constexpr unsigned kBlockInfoBlock = 0, kModuleBlock = 8, kConstantsBlock = 11, kMetadataBlock = 15;
  static constexpr int kMaxDepth = 16;
  static constexpr size_t kMaxAbbrevOps = 64, kMaxStoredOps = 16u << 20;
  // Bounds on hostile input: metadata entries, and abbreviation definitions copied from
  // BLOCKINFO into blocks (each block gets its own copy).
  static constexpr size_t kMaxMetadata = 1u << 20, kMaxCopiedAbbrevs = 1u << 20;
  size_t copied_abbrevs_ = 0;

  struct AbbrevOp {
    uint8_t enc;  // 0 literal, 1 fixed, 2 vbr, 3 array, 4 char6, 5 blob
    uint64_t value;
  };
  using Abbrev = std::vector<AbbrevOp>;
  enum class MdKind { kOther, kValue, kNode };
  struct Md {
    MdKind kind = MdKind::kOther;
    uint64_t value = 0;          // kValue: absolute value id
    std::vector<uint64_t> ops;   // kNode: operand metadata ids + 1 (0 = null)
  };

  bool Bad(const std::string& why) {
    *err_ = "DXIL metadata: " + why;
    return false;
  }

  static bool ReadDefinition(BitReader& r, Abbrev* a) {
    uint64_t n;
    if (!r.Vbr(5, &n) || n == 0 || n > kMaxAbbrevOps) return false;
    for (uint64_t i = 0; i < n; ++i) {
      uint64_t literal, enc, v = 0;
      if (!r.Read(1, &literal)) return false;
      if (literal) {
        if (!r.Vbr(8, &v)) return false;
        a->push_back({0, v});
        continue;
      }
      if (!r.Read(3, &enc) || enc < 1 || enc > 5) return false;
      if (enc == 1 || enc == 2) {
        if (!r.Vbr(5, &v) || v > 64 || (enc == 2 && v == 1)) return false;
        if (v == 0) {  // a zero-width field is the literal 0
          a->push_back({0, 0});
          continue;
        }
      }
      a->push_back({static_cast<uint8_t>(enc), v});
    }
    for (size_t i = 0; i < a->size(); ++i) {
      const uint8_t e = (*a)[i].enc;
      if ((e == 3 || e == 5) && i == 0) return false;  // the record code is a scalar
      if (e == 5 && i + 1 != a->size()) return false;  // a blob is the last operand
      if (e == 3) {  // an array is followed by exactly one fixed, vbr or char6 element encoding
        if (i + 2 != a->size()) return false;
        const uint8_t elt = (*a)[i + 1].enc;
        if (elt != 1 && elt != 2 && elt != 4) return false;
      }
    }
    return true;
  }

  static bool ReadScalar(BitReader& r, const AbbrevOp& op, uint64_t* v) {
    switch (op.enc) {
      case 0: *v = op.value; return true;
      case 1: return r.Read(static_cast<unsigned>(op.value), v);
      case 2: return r.Vbr(static_cast<unsigned>(op.value), v);
      case 4: {
        static const char kChar6[] = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._";
        uint64_t c;
        if (!r.Read(6, &c)) return false;
        *v = static_cast<uint8_t>(kChar6[c]);
        return true;
      }
      default: return false;
    }
  }

  static bool ReadRecord(BitReader& r, const Abbrev& a, uint32_t* code, std::vector<uint64_t>* ops) {
    ops->clear();
    uint64_t c;
    if (!ReadScalar(r, a[0], &c) || c > 0xFFFFFFFFu) return false;
    *code = static_cast<uint32_t>(c);
    for (size_t i = 1; i < a.size(); ++i) {
      if (a[i].enc == 3) {  // array: vbr6 count, then elements of the next encoding
        uint64_t n;
        if (!r.Vbr(6, &n) || n > r.remaining()) return false;  // each element takes >= 1 bit
        for (uint64_t k = 0; k < n; ++k) {
          uint64_t v;
          if (!ReadScalar(r, a[i + 1], &v)) return false;
          ops->push_back(v);
        }
        return true;
      }
      if (a[i].enc == 5) {  // blob: vbr6 length, align, bytes, align
        uint64_t n;
        if (!r.Vbr(6, &n) || !r.Align32() || n > r.remaining() / 8) return false;
        for (uint64_t k = 0; k < n; ++k) {
          uint64_t v;
          if (!r.Read(8, &v)) return false;
          ops->push_back(v);
        }
        return r.Align32();
      }
      uint64_t v;
      if (!ReadScalar(r, a[i], &v)) return false;
      ops->push_back(v);
    }
    return true;
  }

  static bool ReadUnabbreviated(BitReader& r, uint32_t* code, std::vector<uint64_t>* ops) {
    ops->clear();
    uint64_t c, n;
    if (!r.Vbr(6, &c) || c > 0xFFFFFFFFu || !r.Vbr(6, &n) || n > r.remaining() / 6) return false;
    *code = static_cast<uint32_t>(c);
    for (uint64_t k = 0; k < n; ++k) {
      uint64_t v;
      if (!r.Vbr(6, &v)) return false;
      ops->push_back(v);
    }
    return true;
  }

  bool ParseBlock(BitReader& r, unsigned block, unsigned width, size_t end, int depth) {
    std::vector<Abbrev> abbrevs;
    if (block != kBlockInfoBlock) {
      auto it = blockinfo_.find(block);
      if (it != blockinfo_.end()) {
        copied_abbrevs_ += it->second.size() + 1;
        if (copied_abbrevs_ > kMaxCopiedAbbrevs) return Bad("too many blocks with BLOCKINFO abbreviations");
        abbrevs = it->second;
      }
    }
    int64_t info_target = -1;  // BLOCKINFO: block id named by the last SETBID
    std::vector<uint64_t> ops;
    for (;;) {
      uint64_t id;
      if (r.pos() >= end || !r.Read(width, &id)) return Bad("block runs past its end");
      if (id == 0) {  // END_BLOCK
        if (!r.Align32() || r.pos() != end) return Bad("block length mismatch");
        return true;
      }
      if (id == 1) {  // ENTER_SUBBLOCK
        uint64_t bid, w, words;
        if (!r.Vbr(8, &bid) || !r.Vbr(4, &w) || !r.Align32() || !r.Read(32, &words)) return Bad("truncated block header");
        const size_t sub_end = r.pos() + static_cast<size_t>(words) * 32;
        if (sub_end > end || w < 2 || w > 32 || depth >= kMaxDepth) return Bad("malformed block header");
        const bool decode = bid == kBlockInfoBlock ||
                            (block == kModuleBlock && (bid == kConstantsBlock || bid == kMetadataBlock));
        if (decode) {
          if (!ParseBlock(r, static_cast<unsigned>(bid), static_cast<unsigned>(w), sub_end, depth + 1)) return false;
        } else if (!r.Seek(sub_end)) {
          return Bad("truncated block");
        }
        continue;
      }
      if (id == 2) {  // DEFINE_ABBREV
        Abbrev a;
        if (!ReadDefinition(r, &a) || ++abbrev_count_ > 4096) return Bad("malformed abbreviation");
        if (block == kBlockInfoBlock) {
          if (info_target < 0) return Bad("abbreviation before SETBID");
          blockinfo_[static_cast<unsigned>(info_target)].push_back(std::move(a));
        } else {
          abbrevs.push_back(std::move(a));
        }
        continue;
      }
      uint32_t code;
      if (id == 3) {
        if (!ReadUnabbreviated(r, &code, &ops)) return Bad("malformed record");
      } else {
        if (id - 4 >= abbrevs.size()) return Bad("undefined abbreviation");
        if (!ReadRecord(r, abbrevs[static_cast<size_t>(id - 4)], &code, &ops)) return Bad("malformed record");
      }
      if (block == kBlockInfoBlock) {
        if (code == 1) {  // SETBID
          if (ops.empty() || ops[0] > 0xFFFFFFFFu) return Bad("malformed SETBID");
          info_target = static_cast<int64_t>(ops[0]);
        }
      } else if (block == kModuleBlock) {
        // GLOBALVAR, FUNCTION, ALIAS_OLD, ALIAS each define the next value id.
        if (code == 7 || code == 8 || code == 9 || code == 14) ++next_value_;
      } else if (block == kConstantsBlock) {
        if (code != 1) {  // every record but SETTYPE defines one constant
          if (code == 2) ints_[next_value_] = 0;  // NULL: how zero integers (i32 0, i1 false) are written
          if (code == 4 && !ops.empty()) ints_[next_value_] = DecodeSigned(ops[0]);  // INTEGER
          ++next_value_;
        }
      } else if (block == kMetadataBlock) {
        if (!MetadataRecord(code, ops)) return false;
      }
    }
  }

  static int64_t DecodeSigned(uint64_t v) {
    if ((v & 1) == 0) return static_cast<int64_t>(v >> 1);
    if (v != 1) return -static_cast<int64_t>(v >> 1);
    return INT64_MIN;
  }

  bool MetadataRecord(uint32_t code, const std::vector<uint64_t>& ops) {
    stored_ops_ += ops.size() + 1;
    if (stored_ops_ > kMaxStoredOps || md_.size() >= kMaxMetadata) return Bad("too much metadata");
    switch (code) {
      case 2: {  // VALUE: [type, value id]
        if (ops.size() != 2) return Bad("malformed VALUE");
        Md m;
        m.kind = MdKind::kValue;
        m.value = ops[1];
        md_.push_back(std::move(m));
        return true;
      }
      case 3:    // NODE: [n x (md id + 1)]
      case 5: {  // DISTINCT_NODE
        Md m;
        m.kind = MdKind::kNode;
        m.ops = ops;
        md_.push_back(std::move(m));
        return true;
      }
      case 4:  // NAME: [chars], names the NAMED_NODE that follows
        name_.clear();
        for (uint64_t c : ops) name_ += static_cast<char>(c & 0xFF);
        have_name_ = true;
        return true;
      case 10:  // NAMED_NODE: [n x md id]
        if (!have_name_) return Bad("NAMED_NODE without NAME");
        if (named_.count(name_)) return Bad("duplicate named metadata " + name_.substr(0, 32));  // LLVM would append
        named_[name_] = ops;
        have_name_ = false;
        return true;
      case 6:   // KIND
      case 11:  // ATTACHMENT
        return true;
      default:
        // STRING (1) and the location / debug-info records (7-9, 12-32) each define one metadata id.
        if (code == 1 || (code >= 7 && code <= 9) || (code >= 12 && code <= 32)) {
          md_.emplace_back();
          return true;
        }
        return Bad("unknown metadata record " + std::to_string(code));
    }
  }

  const Md* Node(uint64_t ref) const {  // ref = metadata id + 1
    if (ref == 0 || ref > md_.size()) return nullptr;
    const Md& m = md_[static_cast<size_t>(ref - 1)];
    return m.kind == MdKind::kNode ? &m : nullptr;
  }

  bool Int(uint64_t ref, int64_t* v) const {  // ref = metadata id + 1 of a ValueAsMetadata integer
    if (ref == 0 || ref > md_.size()) return false;
    const Md& m = md_[static_cast<size_t>(ref - 1)];
    if (m.kind != MdKind::kValue) return false;
    auto it = ints_.find(m.value);
    if (it == ints_.end()) return false;
    *v = it->second;
    return true;
  }

  // !dx.resources = !{!{SRVs, UAVs, CBVs, Samplers}}; each UAV is
  // !{i32 id, symbol, name, i32 space, i32 lower, i32 range, i32 kind, i1 coherent, i1 counter, i1 rov, ext}
  // with ext = !{i32 tag, value, ...} and tag 1 = structured element stride.
  bool Extract(std::vector<UavDecl>* out) {
    auto it = named_.find("dx.resources");
    if (it == named_.end()) return true;  // the shader declares no resources
    if (it->second.size() != 1) return Bad("dx.resources has " + std::to_string(it->second.size()) + " operands");
    const Md* root = Node(it->second[0] + 1);
    if (!root || root->ops.size() < 2) return Bad("malformed dx.resources");
    if (root->ops[1] == 0) return true;  // no UAVs
    const Md* list = Node(root->ops[1]);
    if (!list) return Bad("malformed UAV list");
    for (uint64_t ref : list->ops) {
      const Md* u = Node(ref);
      int64_t space, lower, range, kind, counter;
      if (!u || u->ops.size() < 10 || !Int(u->ops[3], &space) || !Int(u->ops[4], &lower) || !Int(u->ops[5], &range) ||
          !Int(u->ops[6], &kind) || !Int(u->ops[8], &counter))
        return Bad("malformed UAV record");
      if (space < 0 || space > 0xFFFFFFFFll || lower < 0 || lower > 0xFFFFFFFFll || kind < 0 || kind > 255)
        return Bad("UAV record out of range");
      UavDecl d;
      d.space = static_cast<uint32_t>(space);
      d.lower = static_cast<uint32_t>(lower);
      // An unbounded array is recorded with range -1 (UINT_MAX); both operands are range-checked
      // before adding, so the sum cannot overflow.
      const bool bounded = range > 0 && range <= 0x100000000ll && lower + range - 1 <= 0xFFFFFFFFll;
      d.upper = bounded ? static_cast<uint32_t>(lower + range - 1) : kUnboundedRange;
      d.kind = static_cast<uint32_t>(kind);
      if (d.kind == kKindRawBuffer) {
        d.cls = UavClass::kRaw;
      } else if (d.kind == kKindStructuredBuffer) {
        d.cls = counter != 0 ? UavClass::kStructuredCounter : UavClass::kStructured;
      } else {
        d.cls = UavClass::kTyped;
      }
      if (u->ops.size() > 10 && u->ops[10] != 0) {
        const Md* ext = Node(u->ops[10]);
        if (!ext || ext->ops.size() % 2 != 0) return Bad("malformed UAV properties");
        for (size_t k = 0; k + 1 < ext->ops.size(); k += 2) {
          int64_t tag, stride;
          if (!Int(ext->ops[k], &tag)) return Bad("malformed UAV property tag");
          if (tag != 1) continue;
          if (!Int(ext->ops[k + 1], &stride) || stride <= 0 || stride > 0xFFFFFFFFll) return Bad("malformed UAV stride");
          d.stride = static_cast<uint32_t>(stride);
        }
      }
      out->push_back(d);
    }
    return true;
  }

  std::string* err_ = nullptr;
  std::map<unsigned, std::vector<Abbrev>> blockinfo_;
  size_t abbrev_count_ = 0;
  uint64_t next_value_ = 0;
  std::unordered_map<uint64_t, int64_t> ints_;
  std::vector<Md> md_;
  size_t stored_ops_ = 0;
  std::string name_;
  bool have_name_ = false;
  std::map<std::string, std::vector<uint64_t>> named_;
};

// UAV declarations of a container, from the DXIL metadata, after checking that
// they agree with PSV0 (register ranges and classes).
bool AnalyzeUavs(const std::vector<uint8_t>& container, std::vector<UavDecl>* out, std::string* err) {
  const uint8_t* psv = nullptr;
  const uint8_t* dxil = nullptr;
  uint32_t psv_size = 0, dxil_size = 0;
  if (!FindPart(container, FourCC('P', 'S', 'V', '0'), &psv, &psv_size)) {
    *err = "container has no valid PSV0 part";
    return false;
  }
  if (!FindPart(container, FourCC('D', 'X', 'I', 'L'), &dxil, &dxil_size) || dxil_size < 24 ||
      LoadU32(dxil + 8) != FourCC('D', 'X', 'I', 'L')) {
    *err = "container has no valid DXIL part";
    return false;
  }
  // DxilProgramHeader: version, size, then the bitcode header {magic, version, offset, size}
  // whose offset counts from the bitcode header itself (byte 8).
  const uint64_t bc_off = 8ull + LoadU32(dxil + 16), bc_size = LoadU32(dxil + 20);
  if (bc_off + bc_size > dxil_size) {
    *err = "DXIL part bitcode out of range";
    return false;
  }
  std::vector<UavDecl> from_psv, from_md;
  if (!ReadPsvUavs(psv, psv_size, &from_psv, err)) return false;
  if (!DxilResourceReader().Read(dxil + bc_off, static_cast<size_t>(bc_size), &from_md, err)) return false;
  auto by_register = [](const UavDecl& a, const UavDecl& b) {
    return a.space != b.space ? a.space < b.space : a.lower < b.lower;
  };
  std::sort(from_psv.begin(), from_psv.end(), by_register);
  std::sort(from_md.begin(), from_md.end(), by_register);
  bool agree = from_psv.size() == from_md.size();
  for (size_t i = 0; agree && i < from_md.size(); ++i) {
    const UavDecl &a = from_psv[i], &b = from_md[i];
    agree = a.space == b.space && a.lower == b.lower && a.upper == b.upper && a.cls == b.cls;
  }
  if (!agree) {
    *err = "UAV declarations in PSV0 (" + std::to_string(from_psv.size()) + ") and DXIL metadata (" +
           std::to_string(from_md.size()) + ") disagree";
    return false;
  }
  for (const auto& d : from_md) {
    if ((d.cls == UavClass::kStructured || d.cls == UavClass::kStructuredCounter) && d.stride == 0) {
      *err = "structured UAV at u" + std::to_string(d.lower) + " has no stride in DXIL metadata";
      return false;
    }
  }
  *out = std::move(from_md);
  return true;
}

std::string UavDeclsJson(const std::vector<UavDecl>& decls) {
  std::ostringstream o;
  o << "[";
  for (size_t i = 0; i < decls.size(); ++i) {
    const auto& d = decls[i];
    o << (i ? "," : "") << "{\"space\":" << d.space << ",\"lower\":" << d.lower << ",\"upper\":";
    if (d.upper == kUnboundedRange) {
      o << "null";
    } else {
      o << d.upper;
    }
    o << ",\"class\":" << Q(UavClassName(d.cls)) << ",\"kind\":" << d.kind;
    if (d.stride) o << ",\"stride\":" << d.stride;
    o << "}";
  }
  o << "]";
  return o.str();
}

int CmdBindings(const std::string& in_path, const std::string& out_path) {
  const char* schema = "shaderlab.runner.bindings/1";
  std::vector<uint8_t> bytes;
  if (!ReadFileBytes(in_path, &bytes) || bytes.empty())
    return Emit(out_path, ErrorDoc(schema, "read_input", E_INVALIDARG, "cannot read " + in_path), 2);
  std::vector<UavDecl> decls;
  std::string err;
  if (!AnalyzeUavs(bytes, &decls, &err)) return Emit(out_path, ErrorDoc(schema, "bindings", E_INVALIDARG, err), 2);
  std::ostringstream o;
  o << "{\"schema\":" << Q(schema) << ",\"runner_version\":" << Q(kVersion) << ",\"status\":\"ok\",\"uavs\":"
    << UavDeclsJson(decls) << "}";
  return Emit(out_path, o.str(), 0);
}

// --------------------------------------------------------------------- run

struct UavSpec {
  UINT slot = 0;
  uint64_t bytes = 0;
  bool readback = false;
  std::string init_file;  // empty => zero-initialised
};

struct Job {
  std::string shader;
  std::string adapter = "hw:0";
  std::string expect_pci;
  UINT groups[3] = {1, 1, 1};
  UINT iterations = 1;
  DWORD timeout_ms = 10000;
  std::vector<uint32_t> constants;
  std::vector<UavSpec> uavs;
};

bool ParseJob(const std::string& path, Job* job, std::string* err) {
  std::ifstream f(Widen(path));
  if (!f) {
    *err = "cannot open job file";
    return false;
  }
  std::string line;
  bool header = false;
  int lineno = 0;
  while (std::getline(f, line)) {
    ++lineno;
    if (!line.empty() && line.back() == '\r') line.pop_back();
    if (line.empty() || line[0] == '#') continue;
    std::istringstream in(line);
    std::string key;
    in >> key;
    auto rest = [&]() {
      std::string r;
      std::getline(in, r);
      size_t p = r.find_first_not_of(' ');
      return p == std::string::npos ? std::string() : r.substr(p);
    };
    auto fail = [&](const std::string& why) {
      *err = "line " + std::to_string(lineno) + ": " + why;
      return false;
    };
    if (key == "shaderlab-job") {
      int v = 0;
      in >> v;
      if (v != 1) return fail("unsupported job version");
      header = true;
    } else if (key == "shader") {
      job->shader = rest();
    } else if (key == "adapter") {
      in >> job->adapter;
    } else if (key == "expect_pci") {
      in >> job->expect_pci;
      if (!in || job->expect_pci.size() != 12) return fail("bad expect_pci");
    } else if (key == "groups") {
      in >> job->groups[0] >> job->groups[1] >> job->groups[2];
      if (!in) return fail("bad groups");
      for (UINT g : job->groups)
        if (g == 0 || g > kMaxGroupsPerDim) return fail("group count out of range");
    } else if (key == "iterations") {
      in >> job->iterations;
      if (!in || job->iterations == 0 || job->iterations > kMaxIterations) return fail("iterations out of range");
    } else if (key == "timeout_ms") {
      in >> job->timeout_ms;
      if (!in || job->timeout_ms == 0) return fail("bad timeout");
    } else if (key == "constants") {
      uint32_t v;
      while (in >> v) job->constants.push_back(v);
      if (job->constants.size() > kMaxConstants) return fail("too many constants");
    } else if (key == "uav") {
      UavSpec u;
      int rb = 0;
      std::string mode;
      in >> u.slot >> u.bytes >> rb >> mode;
      if (!in) return fail("bad uav directive");
      if (u.slot >= kMaxUavs) return fail("uav slot out of range");
      if (u.bytes == 0 || u.bytes > kMaxUavBytes || (u.bytes % 4) != 0) return fail("uav size invalid");
      u.readback = rb != 0;
      if (mode == "file") {
        u.init_file = rest();
        if (u.init_file.empty()) return fail("missing init file");
      } else if (mode != "zero") {
        return fail("uav init must be zero or file");
      }
      for (const auto& other : job->uavs)
        if (other.slot == u.slot) return fail("duplicate uav slot");
      job->uavs.push_back(u);
      if (job->uavs.size() > kMaxUavs) return fail("too many uavs");
    } else {
      return fail("unknown directive '" + key + "'");
    }
  }
  if (!header) {
    *err = "missing 'shaderlab-job 1' header";
    return false;
  }
  if (job->shader.empty()) {
    *err = "missing shader";
    return false;
  }
  return true;
}

// The descriptor each job buffer gets, derived from the shader's declarations.
struct UavView {
  bool declared = false;    // the shader declares this register
  bool structured = false;  // structured view with `stride`; otherwise a raw (R32_TYPELESS) view
  uint32_t stride = 4;
  uint64_t num_elements = 0;
};

std::string RegisterRange(const UavDecl& d) {
  std::string s = "u" + std::to_string(d.lower);
  if (d.upper == kUnboundedRange) {
    s += " (unbounded array)";
  } else if (d.upper != d.lower) {
    s += "..u" + std::to_string(d.upper);
  }
  if (d.space != 0) s += " in space" + std::to_string(d.space);
  return s;
}

// Every register the shader declares must be a raw or structured buffer the
// job provides. Views cover whole elements of the buffer only; a buffer the
// shader does not declare gets a raw view it never touches.
bool PlanViews(const std::vector<UavDecl>& decls, const Job& job, std::vector<UavView>* views, std::string* err) {
  int slot_to_buf[kMaxUavs];
  std::fill(std::begin(slot_to_buf), std::end(slot_to_buf), -1);
  views->assign(job.uavs.size(), UavView{});
  for (size_t i = 0; i < job.uavs.size(); ++i) {
    slot_to_buf[job.uavs[i].slot] = static_cast<int>(i);
    (*views)[i].num_elements = job.uavs[i].bytes / 4;
  }
  for (const auto& d : decls) {
    if (d.space != 0 || d.upper == kUnboundedRange || d.upper >= kMaxUavs) {
      *err = "shader declares " + RegisterRange(d) + "; only u0..u7 in space0 can be bound";
      return false;
    }
    if (d.upper != d.lower) {
      // A resource array is indexed by a descriptor index that D3D12 does not bounds-check:
      // an index past the array could reach other descriptors or past the heap.
      *err = "shader declares the resource array " + RegisterRange(d) + "; UAV arrays are not supported";
      return false;
    }
    if (d.cls == UavClass::kTyped) {
      *err = RegisterRange(d) + (d.kind == kKindTypedBuffer ? " is a typed buffer (RWBuffer)" : " is a texture UAV") +
             "; only RWStructuredBuffer and RWByteAddressBuffer are supported";
      return false;
    }
    if (d.cls == UavClass::kStructuredCounter) {
      *err = RegisterRange(d) + " uses a UAV counter (Append/ConsumeStructuredBuffer or IncrementCounter), which is not supported";
      return false;
    }
    const bool structured = d.cls == UavClass::kStructured;
    if (structured && (d.stride % 4 != 0 || d.stride > 2048)) {
      *err = RegisterRange(d) + " has " + std::to_string(d.stride) +
             "-byte elements; structured strides must be a multiple of 4 and at most 2048";
      return false;
    }
    for (uint32_t s = d.lower; s <= d.upper; ++s) {
      const int b = slot_to_buf[s];
      if (b < 0) {
        *err = "shader declares u" + std::to_string(s) + " but the job binds no buffer there";
        return false;
      }
      UavView& v = (*views)[static_cast<size_t>(b)];
      const uint64_t bytes = job.uavs[static_cast<size_t>(b)].bytes;
      v.declared = true;
      v.structured = structured;
      v.stride = structured ? d.stride : 4;
      v.num_elements = bytes / v.stride;
      if (v.num_elements == 0) {
        *err = "buffer u" + std::to_string(s) + " holds " + std::to_string(bytes) + " bytes, less than one " +
               std::to_string(v.stride) + "-byte element";
        return false;
      }
    }
  }
  return true;
}

class Runner {
 public:
  Runner(const Job& job, std::string job_dir) : job_(job), dir_(std::move(job_dir)) {}

  int Run(const std::string& out_path) {
    const char* schema = "shaderlab.runner.result/1";
    out_path_ = out_path;
    std::string stage, msg;
    HRESULT hr = Execute(&stage, &msg);
    std::string extra = adapter_json_.empty() ? std::string() : "\"adapter\":" + adapter_json_;
    if (!caps_json_.empty()) extra += (extra.empty() ? "" : ",") + std::string("\"device\":") + caps_json_;
    if (FAILED(hr)) {
      if (device_) {
        HRESULT removed = device_->GetDeviceRemovedReason();
        if (FAILED(removed))
          msg += " (device removed: " + Hex32(static_cast<uint32_t>(removed)) + ")";
      }
      return Emit(out_path, ErrorDoc(schema, stage, hr, msg, extra), 2);
    }
    std::ostringstream o;
    o << "{\"schema\":" << Q(schema) << ",\"runner_version\":" << Q(kVersion) << ",\"status\":\"ok\","
      << extra << ",\"pso_create_us\":" << pso_create_us_
      << ",\"timestamp_frequency\":" << ts_freq_ << ",\"iterations\":[";
    for (size_t i = 0; i < iters_.size(); ++i) {
      const auto& it = iters_[i];
      o << (i ? "," : "") << "{\"cpu_submit_wait_us\":" << it.cpu_us << ",\"gpu_ticks\":"
        << (it.has_ts ? std::to_string(it.gpu_ticks) : std::string("null"))
        << ",\"output_fnv1a64\":{";
      for (size_t k = 0; k < it.hashes.size(); ++k)
        o << (k ? "," : "") << "\"u" << it.hashes[k].first << "\":" << Q(Hex64(it.hashes[k].second));
      o << "}}";
    }
    o << "],\"outputs\":[";
    for (size_t i = 0; i < outputs_.size(); ++i)
      o << (i ? "," : "") << "{\"slot\":" << outputs_[i].first << ",\"file\":" << Q(outputs_[i].second) << "}";
    o << "],\"bindings\":" << BindingsJson() << "}";
    return Emit(out_path, o.str(), 0);
  }

 private:
  struct Iter {
    double cpu_us = 0;
    uint64_t gpu_ticks = 0;
    bool has_ts = false;
    std::vector<std::pair<UINT, uint64_t>> hashes;
  };

  HRESULT Fail(std::string* stage, std::string* msg, const char* s, const std::string& m, HRESULT hr) {
    *stage = s;
    *msg = m;
    return FAILED(hr) ? hr : E_FAIL;
  }

  // One entry per job buffer: the view it was bound with.
  std::string BindingsJson() const {
    std::ostringstream o;
    o << "[";
    for (size_t i = 0; i < views_.size(); ++i) {
      const UavView& v = views_[i];
      const uint64_t bytes = job_.uavs[i].bytes;
      o << (i ? "," : "") << "{\"slot\":" << job_.uavs[i].slot << ",\"bytes\":" << bytes
        << ",\"view\":" << (v.structured ? "\"structured\"" : "\"raw\"");
      if (v.structured) o << ",\"stride\":" << v.stride;
      o << ",\"num_elements\":" << v.num_elements << ",\"declared\":" << (v.declared ? "true" : "false");
      const uint64_t tail = bytes - v.num_elements * v.stride;
      if (tail) o << ",\"unreachable_tail_bytes\":" << tail;
      o << "}";
    }
    o << "]";
    return o.str();
  }

  HRESULT Execute(std::string* stage, std::string* msg) {
    HRESULT hr;
    // The shader's UAV declarations decide every view; read them before touching any adapter.
    std::vector<uint8_t> dxil;
    if (!ReadFileBytes(job_.shader, &dxil) || dxil.empty())
      return Fail(stage, msg, "shader", "cannot read shader container", E_INVALIDARG);
    {
      std::vector<UavDecl> decls;
      std::string why;
      if (!AnalyzeUavs(dxil, &decls, &why) || !PlanViews(decls, job_, &views_, &why))
        return Fail(stage, msg, "bindings", why, E_INVALIDARG);
    }

    ComPtr<IDXGIFactory4> factory;
    if (FAILED(hr = CreateDXGIFactory2(0, IID_PPV_ARGS(&factory)))) return Fail(stage, msg, "dxgi", "CreateDXGIFactory2", hr);
    ComPtr<IDXGIAdapter1> adapter;
    if (job_.adapter == "warp") {
      if (FAILED(hr = factory->EnumWarpAdapter(IID_PPV_ARGS(&adapter)))) return Fail(stage, msg, "adapter", "EnumWarpAdapter", hr);
    } else if (job_.adapter.rfind("hw:", 0) == 0) {
      auto hw = HardwareAdapters(factory.Get());
      char* end = nullptr;
      unsigned long idx = std::strtoul(job_.adapter.c_str() + 3, &end, 10);
      if (!end || *end != '\0' || idx >= hw.size())
        return Fail(stage, msg, "adapter", "no such hardware adapter: " + job_.adapter, E_INVALIDARG);
      adapter = hw[idx];
    } else {
      return Fail(stage, msg, "adapter", "bad adapter selector: " + job_.adapter, E_INVALIDARG);
    }
    AdapterInfo info = Describe(adapter.Get(), job_.adapter);
    adapter_json_ = AdapterJson(info);
    if (!job_.expect_pci.empty()) {
      std::string actual = PciString(info);
      std::string want = job_.expect_pci;
      std::transform(want.begin(), want.end(), want.begin(),
                     [](unsigned char ch) { return static_cast<char>(std::tolower(ch)); });
      if (actual != want)
        return Fail(stage, msg, "adapter_identity",
                    job_.adapter + " has PCI " + (actual.empty() ? std::string("n/a") : actual) + ", expected " + want,
                    E_ACCESSDENIED);
    }

    if (FAILED(hr = D3D12CreateDevice(adapter.Get(), D3D_FEATURE_LEVEL_11_0, IID_PPV_ARGS(&device_))))
      return Fail(stage, msg, "device", "D3D12CreateDevice", hr);
    caps_json_ = DeviceCapsJson(device_.Get());

    // Root signature: optional root constants at b0, then one descriptor table
    // holding u0..u7 (space0). Unlike root UAVs, table descriptors carry the
    // buffer's extent, so the hardware bounds-checks every access.
    std::vector<D3D12_ROOT_PARAMETER> params;
    if (!job_.constants.empty()) {
      D3D12_ROOT_PARAMETER p{};
      p.ParameterType = D3D12_ROOT_PARAMETER_TYPE_32BIT_CONSTANTS;
      p.Constants.ShaderRegister = 0;
      p.Constants.RegisterSpace = 0;
      p.Constants.Num32BitValues = static_cast<UINT>(job_.constants.size());
      p.ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;
      params.push_back(p);
    }
    const UINT uav_table_param = static_cast<UINT>(params.size());
    D3D12_DESCRIPTOR_RANGE uav_range{};
    uav_range.RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_UAV;
    uav_range.NumDescriptors = kMaxUavs;
    uav_range.BaseShaderRegister = 0;
    uav_range.RegisterSpace = 0;
    uav_range.OffsetInDescriptorsFromTableStart = 0;
    {
      D3D12_ROOT_PARAMETER p{};
      p.ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
      p.DescriptorTable.NumDescriptorRanges = 1;
      p.DescriptorTable.pDescriptorRanges = &uav_range;
      p.ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;
      params.push_back(p);
    }
    // Root signature 1.0 on purpose. In 1.0 every descriptor range behaves as
    // DESCRIPTORS_VOLATILE | DATA_VOLATILE ("Root Signature Version 1.1", learn.microsoft.com),
    // and the D3D12 resource-binding spec defines out-of-bounds buffer view accesses as safe
    // (reads 0, writes dropped) only for volatile descriptors. A 1.1 UAV range with default
    // flags is DESCRIPTORS_STATIC, where out-of-bounds access is undefined (may reset the
    // device). Do not switch to 1.1 without DESCRIPTORS_VOLATILE (or
    // DESCRIPTORS_STATIC_KEEPING_BUFFER_BOUNDS_CHECKS). Root descriptors are not used:
    // they have no bounds checking at all.
    D3D12_ROOT_SIGNATURE_DESC rs{};
    rs.NumParameters = static_cast<UINT>(params.size());
    rs.pParameters = params.empty() ? nullptr : params.data();
    ComPtr<ID3DBlob> rs_blob, rs_err;
    if (FAILED(hr = D3D12SerializeRootSignature(&rs, D3D_ROOT_SIGNATURE_VERSION_1, &rs_blob, &rs_err))) {
      std::string m = rs_err ? std::string(static_cast<const char*>(rs_err->GetBufferPointer()), rs_err->GetBufferSize()) : "";
      return Fail(stage, msg, "root_signature", "D3D12SerializeRootSignature: " + m, hr);
    }
    ComPtr<ID3D12RootSignature> root_sig;
    if (FAILED(hr = device_->CreateRootSignature(0, rs_blob->GetBufferPointer(), rs_blob->GetBufferSize(), IID_PPV_ARGS(&root_sig))))
      return Fail(stage, msg, "root_signature", "CreateRootSignature", hr);

    D3D12_COMPUTE_PIPELINE_STATE_DESC pso_desc{};
    pso_desc.pRootSignature = root_sig.Get();
    pso_desc.CS.pShaderBytecode = dxil.data();
    pso_desc.CS.BytecodeLength = dxil.size();
    ComPtr<ID3D12PipelineState> pso;
    auto t0 = std::chrono::steady_clock::now();
    hr = device_->CreateComputePipelineState(&pso_desc, IID_PPV_ARGS(&pso));
    pso_create_us_ = std::chrono::duration<double, std::micro>(std::chrono::steady_clock::now() - t0).count();
    if (FAILED(hr))
      return Fail(stage, msg, "pipeline",
                  "CreateComputePipelineState failed (shader/root-signature mismatch, unsigned DXIL, or unsupported shader model)", hr);

    // Buffers.
    struct Buf {
      ComPtr<ID3D12Resource> gpu, upload, readback;
    };
    std::vector<Buf> bufs(job_.uavs.size());
    D3D12_HEAP_PROPERTIES heap_default{D3D12_HEAP_TYPE_DEFAULT};
    D3D12_HEAP_PROPERTIES heap_upload{D3D12_HEAP_TYPE_UPLOAD};
    D3D12_HEAP_PROPERTIES heap_readback{D3D12_HEAP_TYPE_READBACK};
    auto buffer_desc = [](uint64_t bytes, D3D12_RESOURCE_FLAGS flags) {
      D3D12_RESOURCE_DESC d{};
      d.Dimension = D3D12_RESOURCE_DIMENSION_BUFFER;
      d.Width = bytes;
      d.Height = 1;
      d.DepthOrArraySize = 1;
      d.MipLevels = 1;
      d.Format = DXGI_FORMAT_UNKNOWN;
      d.SampleDesc.Count = 1;
      d.Layout = D3D12_TEXTURE_LAYOUT_ROW_MAJOR;
      d.Flags = flags;
      return d;
    };
    for (size_t i = 0; i < job_.uavs.size(); ++i) {
      const auto& u = job_.uavs[i];
      auto gd = buffer_desc(u.bytes, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
      if (FAILED(hr = device_->CreateCommittedResource(&heap_default, D3D12_HEAP_FLAG_NONE, &gd, D3D12_RESOURCE_STATE_COMMON, nullptr, IID_PPV_ARGS(&bufs[i].gpu))))
        return Fail(stage, msg, "resources", "create gpu buffer", hr);
      auto ud = buffer_desc(u.bytes, D3D12_RESOURCE_FLAG_NONE);
      if (FAILED(hr = device_->CreateCommittedResource(&heap_upload, D3D12_HEAP_FLAG_NONE, &ud, D3D12_RESOURCE_STATE_GENERIC_READ, nullptr, IID_PPV_ARGS(&bufs[i].upload))))
        return Fail(stage, msg, "resources", "create upload buffer", hr);
      std::vector<uint8_t> init(static_cast<size_t>(u.bytes), 0);
      if (!u.init_file.empty()) {
        std::vector<uint8_t> file;
        if (!ReadFileBytes(u.init_file, &file) || file.size() != u.bytes)
          return Fail(stage, msg, "resources", "init file missing or size mismatch for u" + std::to_string(u.slot), E_INVALIDARG);
        init.swap(file);
      }
      void* p = nullptr;
      D3D12_RANGE none{0, 0};
      if (FAILED(hr = bufs[i].upload->Map(0, &none, &p))) return Fail(stage, msg, "resources", "map upload", hr);
      std::memcpy(p, init.data(), init.size());
      bufs[i].upload->Unmap(0, nullptr);
      if (u.readback) {
        if (FAILED(hr = device_->CreateCommittedResource(&heap_readback, D3D12_HEAP_FLAG_NONE, &ud, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&bufs[i].readback))))
          return Fail(stage, msg, "resources", "create readback buffer", hr);
      }
    }

    // Descriptors: slot s of the table is u<s>. Every slot first gets a null
    // descriptor (reads return 0, writes are dropped); each job buffer then gets a
    // view of exactly its whole elements.
    D3D12_DESCRIPTOR_HEAP_DESC hd{};
    hd.Type = D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV;
    hd.NumDescriptors = kMaxUavs;
    hd.Flags = D3D12_DESCRIPTOR_HEAP_FLAG_SHADER_VISIBLE;
    ComPtr<ID3D12DescriptorHeap> uav_heap;
    if (FAILED(hr = device_->CreateDescriptorHeap(&hd, IID_PPV_ARGS(&uav_heap))))
      return Fail(stage, msg, "descriptors", "CreateDescriptorHeap", hr);
    const UINT inc = device_->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);
    const D3D12_CPU_DESCRIPTOR_HANDLE heap_cpu = uav_heap->GetCPUDescriptorHandleForHeapStart();
    auto slot_handle = [&](UINT slot) {
      D3D12_CPU_DESCRIPTOR_HANDLE h = heap_cpu;
      h.ptr += static_cast<SIZE_T>(slot) * inc;
      return h;
    };
    for (UINT s = 0; s < kMaxUavs; ++s) {
      D3D12_UNORDERED_ACCESS_VIEW_DESC nd{};
      nd.Format = DXGI_FORMAT_R32_TYPELESS;
      nd.ViewDimension = D3D12_UAV_DIMENSION_BUFFER;
      nd.Buffer.Flags = D3D12_BUFFER_UAV_FLAG_RAW;
      device_->CreateUnorderedAccessView(nullptr, nullptr, &nd, slot_handle(s));
    }
    for (size_t i = 0; i < bufs.size(); ++i) {
      const UavView& v = views_[i];
      D3D12_UNORDERED_ACCESS_VIEW_DESC vd{};
      vd.ViewDimension = D3D12_UAV_DIMENSION_BUFFER;
      vd.Buffer.FirstElement = 0;
      vd.Buffer.NumElements = static_cast<UINT>(v.num_elements);
      if (v.structured) {
        vd.Format = DXGI_FORMAT_UNKNOWN;
        vd.Buffer.StructureByteStride = v.stride;
        vd.Buffer.Flags = D3D12_BUFFER_UAV_FLAG_NONE;
      } else {
        vd.Format = DXGI_FORMAT_R32_TYPELESS;
        vd.Buffer.Flags = D3D12_BUFFER_UAV_FLAG_RAW;
      }
      device_->CreateUnorderedAccessView(bufs[i].gpu.Get(), nullptr, &vd, slot_handle(job_.uavs[i].slot));
    }
    if (FAILED(hr = device_->GetDeviceRemovedReason()))
      return Fail(stage, msg, "descriptors", "device lost while creating UAV descriptors", hr);

    D3D12_COMMAND_QUEUE_DESC qd{};
    qd.Type = D3D12_COMMAND_LIST_TYPE_COMPUTE;
    ComPtr<ID3D12CommandQueue> queue;
    if (FAILED(hr = device_->CreateCommandQueue(&qd, IID_PPV_ARGS(&queue)))) return Fail(stage, msg, "queue", "CreateCommandQueue", hr);
    if (FAILED(queue->GetTimestampFrequency(&ts_freq_))) ts_freq_ = 0;
    ComPtr<ID3D12CommandAllocator> alloc;
    if (FAILED(hr = device_->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_COMPUTE, IID_PPV_ARGS(&alloc)))) return Fail(stage, msg, "queue", "CreateCommandAllocator", hr);
    ComPtr<ID3D12GraphicsCommandList> list;
    if (FAILED(hr = device_->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_COMPUTE, alloc.Get(), nullptr, IID_PPV_ARGS(&list)))) return Fail(stage, msg, "queue", "CreateCommandList", hr);
    list->Close();
    ComPtr<ID3D12Fence> fence;
    if (FAILED(hr = device_->CreateFence(0, D3D12_FENCE_FLAG_NONE, IID_PPV_ARGS(&fence)))) return Fail(stage, msg, "queue", "CreateFence", hr);
    HANDLE event = CreateEventW(nullptr, FALSE, FALSE, nullptr);
    if (!event) return Fail(stage, msg, "queue", "CreateEvent", HRESULT_FROM_WIN32(GetLastError()));

    D3D12_QUERY_HEAP_DESC qh{};
    qh.Type = D3D12_QUERY_HEAP_TYPE_TIMESTAMP;
    qh.Count = 2;
    ComPtr<ID3D12QueryHeap> query_heap;
    ComPtr<ID3D12Resource> query_rb;
    bool timestamps = ts_freq_ != 0 && SUCCEEDED(device_->CreateQueryHeap(&qh, IID_PPV_ARGS(&query_heap)));
    if (timestamps) {
      auto qd2 = buffer_desc(2 * sizeof(uint64_t), D3D12_RESOURCE_FLAG_NONE);
      timestamps = SUCCEEDED(device_->CreateCommittedResource(&heap_readback, D3D12_HEAP_FLAG_NONE, &qd2, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&query_rb)));
    }

    auto transition = [&](ID3D12Resource* r, D3D12_RESOURCE_STATES a, D3D12_RESOURCE_STATES b) {
      D3D12_RESOURCE_BARRIER br{};
      br.Type = D3D12_RESOURCE_BARRIER_TYPE_TRANSITION;
      br.Transition.pResource = r;
      br.Transition.Subresource = D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES;
      br.Transition.StateBefore = a;
      br.Transition.StateAfter = b;
      list->ResourceBarrier(1, &br);
    };

    uint64_t fence_value = 0;
    for (UINT it = 0; it < job_.iterations; ++it) {
      if (FAILED(hr = alloc->Reset())) return Fail(stage, msg, "record", "allocator reset", hr);
      if (FAILED(hr = list->Reset(alloc.Get(), pso.Get()))) return Fail(stage, msg, "record", "list reset", hr);
      for (auto& b : bufs) {
        transition(b.gpu.Get(), D3D12_RESOURCE_STATE_COMMON, D3D12_RESOURCE_STATE_COPY_DEST);
        list->CopyResource(b.gpu.Get(), b.upload.Get());
        transition(b.gpu.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
      }
      ID3D12DescriptorHeap* heaps[] = {uav_heap.Get()};
      list->SetDescriptorHeaps(1, heaps);
      list->SetComputeRootSignature(root_sig.Get());
      if (!job_.constants.empty())
        list->SetComputeRoot32BitConstants(0, static_cast<UINT>(job_.constants.size()), job_.constants.data(), 0);
      list->SetComputeRootDescriptorTable(uav_table_param, uav_heap->GetGPUDescriptorHandleForHeapStart());
      if (timestamps) list->EndQuery(query_heap.Get(), D3D12_QUERY_TYPE_TIMESTAMP, 0);
      list->Dispatch(job_.groups[0], job_.groups[1], job_.groups[2]);
      if (timestamps) list->EndQuery(query_heap.Get(), D3D12_QUERY_TYPE_TIMESTAMP, 1);
      D3D12_RESOURCE_BARRIER uavb{};
      uavb.Type = D3D12_RESOURCE_BARRIER_TYPE_UAV;
      uavb.UAV.pResource = nullptr;
      list->ResourceBarrier(1, &uavb);
      for (size_t i = 0; i < bufs.size(); ++i) {
        if (bufs[i].readback) {
          transition(bufs[i].gpu.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE);
          list->CopyResource(bufs[i].readback.Get(), bufs[i].gpu.Get());
          transition(bufs[i].gpu.Get(), D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_COMMON);
        } else {
          transition(bufs[i].gpu.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COMMON);
        }
      }
      if (timestamps) list->ResolveQueryData(query_heap.Get(), D3D12_QUERY_TYPE_TIMESTAMP, 0, 2, query_rb.Get(), 0);
      if (FAILED(hr = list->Close())) return Fail(stage, msg, "record", "command list close", hr);

      ID3D12CommandList* lists[] = {list.Get()};
      auto c0 = std::chrono::steady_clock::now();
      queue->ExecuteCommandLists(1, lists);
      ++fence_value;
      if (FAILED(hr = queue->Signal(fence.Get(), fence_value))) return Fail(stage, msg, "execute", "queue signal", hr);
      if (fence->GetCompletedValue() < fence_value) {
        fence->SetEventOnCompletion(fence_value, event);
        if (WaitForSingleObject(event, job_.timeout_ms) != WAIT_OBJECT_0) {
          // GPU work is still in flight: report, then terminate without running
          // destructors so nothing is released while the GPU may still use it.
          std::string extra = "\"adapter\":" + adapter_json_;
          if (!caps_json_.empty()) extra += ",\"device\":" + caps_json_;
          Emit(out_path_,
               ErrorDoc("shaderlab.runner.result/1", "timeout", HRESULT_FROM_WIN32(WAIT_TIMEOUT),
                        "GPU fence wait timed out after " + std::to_string(job_.timeout_ms) +
                            " ms; runner terminated with work in flight",
                        extra),
               2);
          std::fflush(stdout);
          TerminateProcess(GetCurrentProcess(), 2);
        }
      }
      Iter rec;
      rec.cpu_us = std::chrono::duration<double, std::micro>(std::chrono::steady_clock::now() - c0).count();
      if (FAILED(hr = device_->GetDeviceRemovedReason())) {
        CloseHandle(event);
        return Fail(stage, msg, "execute", "device removed during execution", hr);
      }
      if (timestamps) {
        void* p = nullptr;
        D3D12_RANGE r{0, 2 * sizeof(uint64_t)};
        if (SUCCEEDED(query_rb->Map(0, &r, &p))) {
          const uint64_t* ts = static_cast<const uint64_t*>(p);
          rec.gpu_ticks = ts[1] >= ts[0] ? ts[1] - ts[0] : 0;
          rec.has_ts = ts[1] >= ts[0];
          D3D12_RANGE none{0, 0};
          query_rb->Unmap(0, &none);
        }
      }
      for (size_t i = 0; i < bufs.size(); ++i) {
        if (!bufs[i].readback) continue;
        const auto& u = job_.uavs[i];
        void* p = nullptr;
        D3D12_RANGE r{0, static_cast<SIZE_T>(u.bytes)};
        if (FAILED(hr = bufs[i].readback->Map(0, &r, &p))) {
          CloseHandle(event);
          return Fail(stage, msg, "readback", "map readback", hr);
        }
        rec.hashes.emplace_back(u.slot, Fnv1a64(static_cast<const uint8_t*>(p), static_cast<size_t>(u.bytes)));
        if (it == 0) {
          std::string file = "out_u" + std::to_string(u.slot) + ".bin";
          if (!WriteFileBytes(dir_ + "\\" + file, p, static_cast<size_t>(u.bytes))) {
            CloseHandle(event);
            return Fail(stage, msg, "readback", "cannot write " + file, E_FAIL);
          }
          outputs_.emplace_back(u.slot, file);
        }
        D3D12_RANGE none{0, 0};
        bufs[i].readback->Unmap(0, &none);
      }
      iters_.push_back(std::move(rec));
    }
    CloseHandle(event);
    return S_OK;
  }

  const Job& job_;
  std::string dir_;
  std::string out_path_;
  ComPtr<ID3D12Device> device_;
  std::string adapter_json_, caps_json_;
  double pso_create_us_ = 0;
  uint64_t ts_freq_ = 0;
  std::vector<Iter> iters_;
  std::vector<std::pair<UINT, std::string>> outputs_;
  std::vector<UavView> views_;  // parallel to job_.uavs
};

int CmdRun(const std::string& job_path, const std::string& out_path) {
  Job job;
  std::string err;
  if (!ParseJob(job_path, &job, &err))
    return Emit(out_path, ErrorDoc("shaderlab.runner.result/1", "job", E_INVALIDARG, err), 3);
  Runner runner(job, DirName(job_path));
  return runner.Run(out_path);
}

int Usage() {
  std::fprintf(stderr,
               "shaderlab-d3d12-runner %s\n"
               "usage:\n"
               "  shaderlab-d3d12-runner list-adapters [--caps sel,sel|all] [--out file.json]\n"
               "  shaderlab-d3d12-runner validate --validator dxil.dll --in shader.dxil [--out-container signed.dxil] [--out file.json]\n"
               "  shaderlab-d3d12-runner bindings --in shader.dxil [--out file.json]\n"
               "  shaderlab-d3d12-runner run --job job.txt [--out file.json]\n",
               kVersion);
  return 3;
}

}  // namespace

int wmain(int argc, wchar_t** argv) {
  // Never show Windows error dialogs; crashes must surface as exit codes.
  SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX);
  if (argc < 2) return Usage();
  std::string cmd = Narrow(argv[1]);
  std::string out, job, validator, in, out_container, caps;
  for (int i = 2; i + 1 < argc; i += 2) {
    std::string k = Narrow(argv[i]), v = Narrow(argv[i + 1]);
    if (k == "--out") out = v;
    else if (k == "--job") job = v;
    else if (k == "--validator") validator = v;
    else if (k == "--in") in = v;
    else if (k == "--out-container") out_container = v;
    else if (k == "--caps") caps = v;
    else return Usage();
  }
  if (cmd == "list-adapters") return CmdListAdapters(out, caps);
  if (cmd == "validate") {
    if (validator.empty() || in.empty()) return Usage();
    HRESULT hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    int rc = CmdValidate(validator, in, out_container, out);
    if (SUCCEEDED(hr)) CoUninitialize();
    return rc;
  }
  if (cmd == "bindings") {
    if (in.empty()) return Usage();
    return CmdBindings(in, out);
  }
  if (cmd == "run") {
    if (job.empty()) return Usage();
    return CmdRun(job, out);
  }
  return Usage();
}
