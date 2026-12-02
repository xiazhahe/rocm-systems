/*
 * Copyright (c) Advanced Micro Devices, Inc., or its affiliates.
 *
 * SPDX-License-Identifier: MIT
 */

#include <hip_test_common.hh>

#if defined(__linux__) && defined(__HIP_PLATFORM_AMD__)
#include <hip_test_process.hh>
#include <algorithm>
#include <array>
#include <fstream>

namespace {
constexpr size_t kBytes = 4096;
constexpr unsigned char kPattern = 0x5a;
}  // namespace

// Run only through SpawnProc, so HIP initializes after the visibility mask is set.
// The importer sees every GPU (as an inference engine worker does when Ray does not
// mask devices), owns a VMM range on device 0 that only device 0 may access, and then
// imports an IPC handle exported from device 1.
TEST_CASE("hipIpcVmmAccessImporter", "[.]") {
  alarm(60);
  const char* path = getenv("HIP_TEST_IPC_VMM_HANDLE");
  REQUIRE(path != nullptr);
  std::ifstream input(path, std::ios::binary);
  hipIpcMemHandle_t handle{};
  REQUIRE(input.read(reinterpret_cast<char*>(&handle), sizeof(handle)).good());

  HIP_CHECK(hipSetDevice(0));
  hipMemAllocationProp prop{};
  prop.type = hipMemAllocationTypePinned;
  prop.location.type = hipMemLocationTypeDevice;
  prop.location.id = 0;
  size_t granularity = 0;
  HIP_CHECK(
      hipMemGetAllocationGranularity(&granularity, &prop, hipMemAllocationGranularityMinimum));
  REQUIRE(granularity >= kBytes);
  hipMemGenericAllocationHandle_t vmm;
  HIP_CHECK(hipMemCreate(&vmm, granularity, &prop, 0));
  void* range = nullptr;
  HIP_CHECK(hipMemAddressReserve(&range, granularity, 0, 0, 0));
  HIP_CHECK(hipMemMap(range, granularity, 0, vmm, 0));
  HIP_CHECK(hipMemRelease(vmm));
  hipMemAccessDesc desc{};
  desc.location.type = hipMemLocationTypeDevice;
  desc.location.id = 0;
  desc.flags = hipMemAccessFlagsProtReadWrite;
  HIP_CHECK(hipMemSetAccess(range, granularity, &desc, 1));

  hipMemLocation other{};
  other.type = hipMemLocationTypeDevice;
  other.id = 1;
  unsigned long long flags = 0;  // NOLINT
  HIP_CHECK(hipMemGetAccess(&flags, &other, range));
  REQUIRE(flags == hipMemAccessFlagsProtNone);

  void* imported = nullptr;
  HIP_CHECK(hipIpcOpenMemHandle(&imported, handle, hipIpcMemLazyEnablePeerAccess));
  HIP_CHECK(hipMemcpy(range, imported, kBytes, hipMemcpyDeviceToDevice));
  HIP_CHECK(hipDeviceSynchronize());
  std::array<unsigned char, kBytes> data{};
  HIP_CHECK(hipMemcpy(data.data(), range, kBytes, hipMemcpyDeviceToHost));
  REQUIRE(std::all_of(data.begin(), data.end(), [](auto v) { return v == kPattern; }));

  // Importing the handle must not grant other devices access to the importer's VMM range.
  flags = 0;
  HIP_CHECK(hipMemGetAccess(&flags, &other, range));
  REQUIRE(flags == hipMemAccessFlagsProtNone);

  HIP_CHECK(hipIpcCloseMemHandle(imported));
  HIP_CHECK(hipMemUnmap(range, granularity));
  HIP_CHECK(hipMemAddressFree(range, granularity));
}

/**
 * Test Description
 * ------------------------
 * Export a hipMalloc buffer from device 1 and import it in a fresh process that sees all
 * devices and already owns a VMM range on device 0 with access granted to device 0 only.
 * The import must not change the VMM range's access: hipMemGetAccess() for device 1 stays
 * hipMemAccessFlagsProtNone. Before the fix, the import's implicit enableP2P re-granted every
 * existing allocation of the device to all peers, VMM ranges included, which also moved the
 * mapped pages to GTT.
 * Test requirements
 * ------------------------
 * Linux, AMD, two GPUs with peer access. HIP_VISIBLE_DEVICES and CUDA_VISIBLE_DEVICES must be
 * unset. Use ROCR_VISIBLE_DEVICES for isolation.
 */
HIP_TEST_CASE(Unit_hipIpcOpenMemHandle_KeepsImporterVmmAccess) {
  for (const char* name : {"HIP_VISIBLE_DEVICES", "CUDA_VISIBLE_DEVICES"}) {
    const char* value = getenv(name);
    if (value != nullptr && *value != '\0') {
      HIP_SKIP_TEST("Use ROCR_VISIBLE_DEVICES to restrict this test's GPUs");
      return;
    }
  }
  int count = 0;
  HIP_CHECK(hipGetDeviceCount(&count));
  if (count < 2) {
    HIP_SKIP_TEST("Requires two GPUs");
    return;
  }
  int can_access = 0;
  HIP_CHECK(hipDeviceCanAccessPeer(&can_access, 0, 1));
  if (!can_access) {
    HIP_SKIP_TEST("Requires peer access from GPU 0 to GPU 1");
    return;
  }
  int vmm = 0;
  HIP_CHECK(hipDeviceGetAttribute(&vmm, hipDeviceAttributeVirtualMemoryManagementSupported, 0));
  if (!vmm) {
    HIP_SKIP_TEST(HipTest::SkipReason::kVmmUnsupported);
    return;
  }
  int previous = 0;
  HIP_CHECK(hipGetDevice(&previous));
  struct Resources {
    int previous;
    void* allocation = nullptr;
    std::string path;
    ~Resources() {
      if (allocation) (void)hipFree(allocation);
      if (!path.empty()) unlink(path.c_str());
      (void)hipSetDevice(previous);
    }
  } resources{previous, nullptr, {}};
  HIP_CHECK(hipSetDevice(1));
  HIP_CHECK(hipMalloc(&resources.allocation, kBytes));
  HIP_CHECK(hipMemset(resources.allocation, kPattern, kBytes));
  HIP_CHECK(hipDeviceSynchronize());
  hipIpcMemHandle_t handle{};
  HIP_CHECK(hipIpcGetMemHandle(&handle, resources.allocation));
  char path[] = "/tmp/hip-ipc-vmm-access-XXXXXX";
  int fd = mkstemp(path);
  REQUIRE(fd >= 0);
  resources.path = path;
  bool written = hip::writeAll(fd, &handle, sizeof(handle));
  close(fd);
  REQUIRE(written);

  hip::SpawnProc importer(getSelfExePath());
  importer.setEnv("HIP_TEST_IPC_VMM_HANDLE", resources.path);
  REQUIRE(importer.run("hipIpcVmmAccessImporter") == 0);
}
#endif
