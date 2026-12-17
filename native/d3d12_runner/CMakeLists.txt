cmake_minimum_required(VERSION 3.20)
project(shaderlab_d3d12_runner LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

add_executable(shaderlab-d3d12-runner src/main.cpp)
target_compile_definitions(shaderlab-d3d12-runner PRIVATE UNICODE _UNICODE WIN32_LEAN_AND_MEAN NOMINMAX)
target_link_libraries(shaderlab-d3d12-runner PRIVATE d3d12 dxgi dxguid gdi32 ole32)
if(MSVC)
  target_compile_options(shaderlab-d3d12-runner PRIVATE /W4 /permissive- /EHsc /utf-8)
  # Static CRT so the runner has no VC++ redistributable dependency.
  set_property(TARGET shaderlab-d3d12-runner PROPERTY MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
endif()
