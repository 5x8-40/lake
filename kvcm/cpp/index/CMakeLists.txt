cmake_minimum_required(VERSION 3.16)
project(kvcm_shared_pool_index LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

option(ENABLE_ASAN "Enable AddressSanitizer + UndefinedBehaviorSanitizer" OFF)
option(ENABLE_TSAN "Enable ThreadSanitizer" OFF)
option(KVCM_BUILD_TESTS "Build unit and integration tests" ON)
option(KVCM_BUILD_BENCH "Build standalone benchmark binary" ON)
option(KVCM_USE_SYSTEM_DEPS "Prefer system nlohmann/json over submodule header" OFF)
option(KVCM_ENABLE_ZMQ "Enable native libzmq SUB ingestion for vLLM/SGLang KV Events" ON)
option(KVCM_WERROR "Treat compiler warnings as errors" ON)

if(ENABLE_ASAN AND ENABLE_TSAN)
  message(FATAL_ERROR "ENABLE_ASAN and ENABLE_TSAN are mutually exclusive")
endif()

set(KVCM_TP_UNORDERED_DENSE "${CMAKE_CURRENT_SOURCE_DIR}/third_party/unordered_dense/include")
set(KVCM_TP_HTTPLIB "${CMAKE_CURRENT_SOURCE_DIR}/third_party/cpp-httplib")
set(KVCM_TP_JSON "${CMAKE_CURRENT_SOURCE_DIR}/third_party/json/single_include")

set(KVCM_USING_SYSTEM_JSON OFF)
if(KVCM_USE_SYSTEM_DEPS)
  find_package(nlohmann_json QUIET)
  if(nlohmann_json_FOUND)
    set(KVCM_USING_SYSTEM_JSON ON)
  endif()
endif()

if(NOT EXISTS "${KVCM_TP_UNORDERED_DENSE}/ankerl/unordered_dense.h" OR
   NOT EXISTS "${KVCM_TP_HTTPLIB}/httplib.h" OR
   (NOT KVCM_USING_SYSTEM_JSON AND NOT EXISTS "${KVCM_TP_JSON}/nlohmann/json.hpp"))
  message(FATAL_ERROR
    "Missing C++ third-party submodules under kvcm/cpp/index/third_party/. Run:\n"
    "  git submodule update --init --depth 1 "
    "kvcm/cpp/index/third_party/unordered_dense "
    "kvcm/cpp/index/third_party/cpp-httplib "
    "kvcm/cpp/index/third_party/json")
endif()

find_package(Threads REQUIRED)
find_package(OpenSSL REQUIRED)

set(KVCM_ZMQ_FOUND OFF)
if(KVCM_ENABLE_ZMQ)
  find_package(PkgConfig QUIET)
  if(PkgConfig_FOUND)
    pkg_check_modules(ZMQ QUIET libzmq>=4.3.4)
  endif()
  if(ZMQ_FOUND)
    set(KVCM_ZMQ_FOUND ON)
  else()
    find_path(ZMQ_MANUAL_INCLUDE_DIR NAMES zmq.h)
    find_library(ZMQ_MANUAL_LIBRARY NAMES zmq)
    if(ZMQ_MANUAL_INCLUDE_DIR AND ZMQ_MANUAL_LIBRARY)
      set(KVCM_ZMQ_FOUND ON)
    else()
      message(FATAL_ERROR
        "KVCM_ENABLE_ZMQ=ON requires libzmq (>= 4.3.4). Install via:\n"
        "  Ubuntu/Debian:   sudo apt-get install -y libzmq3-dev pkg-config\n"
        "  openEuler/HCE:   dnf install -y --disablerepo='*' --enablerepo='base,updates,openEuler-everything' zeromq-devel\n"
        "Or disable native ZMQ ingestion with -DKVCM_ENABLE_ZMQ=OFF.")
    endif()
  endif()
endif()

add_library(kvcm_index_core STATIC
  src/hasher.cpp
  src/instance_directory.cpp
  src/chunk_table.cpp
  src/hbm_table.cpp
  src/block_ref_table.cpp
  src/session_table.cpp
  src/hotness_sketch.cpp
  src/zmq_subscriber.cpp
  src/index_engine.cpp
  src/http_server.cpp
)

target_include_directories(kvcm_index_core
  PUBLIC
    $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
)

# Mark third-party header directories as SYSTEM so strict compiler warnings
# apply only to kvcm_index sources.
target_include_directories(kvcm_index_core SYSTEM
  PUBLIC
    $<BUILD_INTERFACE:${KVCM_TP_UNORDERED_DENSE}>
    $<BUILD_INTERFACE:${KVCM_TP_HTTPLIB}>
)

if(KVCM_USING_SYSTEM_JSON)
  target_link_libraries(kvcm_index_core PUBLIC nlohmann_json::nlohmann_json)
else()
  target_include_directories(kvcm_index_core SYSTEM
    PUBLIC
      $<BUILD_INTERFACE:${KVCM_TP_JSON}>
  )
endif()

if(KVCM_ZMQ_FOUND)
  target_compile_definitions(kvcm_index_core PUBLIC KVCM_HAS_ZMQ=1)
  if(ZMQ_FOUND)
    target_include_directories(kvcm_index_core SYSTEM PUBLIC ${ZMQ_INCLUDE_DIRS})
    target_link_directories(kvcm_index_core PUBLIC ${ZMQ_LIBRARY_DIRS})
    target_link_libraries(kvcm_index_core PUBLIC ${ZMQ_LIBRARIES})
  else()
    target_include_directories(kvcm_index_core SYSTEM PUBLIC ${ZMQ_MANUAL_INCLUDE_DIR})
    target_link_libraries(kvcm_index_core PUBLIC ${ZMQ_MANUAL_LIBRARY})
  endif()
endif()

target_link_libraries(kvcm_index_core
  PUBLIC
    OpenSSL::Crypto
    Threads::Threads
)

target_compile_definitions(kvcm_index_core
  PUBLIC
    CPPHTTPLIB_TCP_NODELAY=true
)

function(kvcm_apply_flags target_name)
  target_compile_options(${target_name} PRIVATE
    -Wall
    -Wextra
    -Wpedantic
    -Wno-unused-parameter
  )
  if(KVCM_WERROR)
    target_compile_options(${target_name} PRIVATE -Werror)
  endif()
  if(CMAKE_CXX_COMPILER_ID STREQUAL "GNU")
    target_compile_options(${target_name} PRIVATE -Wno-maybe-uninitialized)
  endif()
  if(ENABLE_ASAN)
    target_compile_options(${target_name} PRIVATE -fsanitize=address,undefined -fno-omit-frame-pointer -g)
    target_link_options(${target_name} PRIVATE -fsanitize=address,undefined)
  elseif(ENABLE_TSAN)
    target_compile_options(${target_name} PRIVATE -fsanitize=thread -fno-omit-frame-pointer -g)
    target_link_options(${target_name} PRIVATE -fsanitize=thread)
  endif()
endfunction()

kvcm_apply_flags(kvcm_index_core)

# Independent Cluster-Management InstanceLoadTable library (strictly decoupled from
# kvcm_index_core and kvcm_index_server: no link or header dependency on the index).
add_library(kvcm_cluster_load STATIC
  cluster_load/src/instance_load_table.cpp
)
target_include_directories(kvcm_cluster_load
  PUBLIC
    $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/cluster_load/include>
)
target_include_directories(kvcm_cluster_load SYSTEM
  PUBLIC
    $<BUILD_INTERFACE:${KVCM_TP_UNORDERED_DENSE}>
)
target_link_libraries(kvcm_cluster_load PUBLIC Threads::Threads)
kvcm_apply_flags(kvcm_cluster_load)

add_executable(kvcm_index_server src/main.cpp)
target_link_libraries(kvcm_index_server PRIVATE kvcm_index_core)
kvcm_apply_flags(kvcm_index_server)

if(KVCM_BUILD_TESTS)
  enable_testing()
  add_executable(kvcm_index_tests tests/test_kvcm_index.cpp)
  target_link_libraries(kvcm_index_tests PRIVATE kvcm_index_core)
  kvcm_apply_flags(kvcm_index_tests)
  add_test(NAME kvcm_index_tests COMMAND kvcm_index_tests)

  add_executable(kvcm_instance_load_tests cluster_load/tests/test_instance_load_table.cpp)
  target_link_libraries(kvcm_instance_load_tests PRIVATE kvcm_cluster_load)
  kvcm_apply_flags(kvcm_instance_load_tests)
  add_test(NAME kvcm_instance_load_tests COMMAND kvcm_instance_load_tests)

  add_executable(kvcm_router_composition_tests tests/test_router_composition.cpp)
  target_link_libraries(kvcm_router_composition_tests PRIVATE kvcm_index_core kvcm_cluster_load)
  kvcm_apply_flags(kvcm_router_composition_tests)
  add_test(NAME kvcm_router_composition_tests COMMAND kvcm_router_composition_tests)

  if(ENABLE_TSAN)
    set_tests_properties(kvcm_index_tests PROPERTIES
      ENVIRONMENT "TSAN_OPTIONS=suppressions=${CMAKE_CURRENT_SOURCE_DIR}/tests/tsan.supp"
    )
    set_tests_properties(kvcm_router_composition_tests PROPERTIES
      ENVIRONMENT "TSAN_OPTIONS=suppressions=${CMAKE_CURRENT_SOURCE_DIR}/tests/tsan.supp"
    )
  endif()
endif()

if(KVCM_BUILD_BENCH)
  add_executable(kvcm_index_bench bench/kvcm_index_bench.cpp)
  target_link_libraries(kvcm_index_bench PRIVATE kvcm_index_core)
  kvcm_apply_flags(kvcm_index_bench)
endif()
