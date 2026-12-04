/*
 * Compatibility shim for Huawei Ascend Bisheng (Clang 15.0.5) + GCC 13/14
 * libstdc++ under -std=c++20.
 *
 * Root cause (DeepInfer Discussion #308, FlashMLA #236, DeepGEMM-Ascend #31):
 *   GCC 13/14's <bits/stl_pair.h> declares constrained operator= overloads
 *   guarded by __cpp_concepts that Clang 15.0.5 rejects with:
 *     "class member cannot be redeclared".
 *
 * Fix:
 *   Force-include this header via `-include bisheng_stl_pair_shim.h` during
 *   build (bisheng-wrapper.sh) and runtime DeepGEMM JIT
 *   (DG_BISHENG_COMPAT_INCLUDE). It temporarily masks __cpp_concepts only
 *   while pulling in <utility>, then restores __cpp_concepts so the rest of
 *   C++20 (including <format>) compiles normally without mutating system
 *   libstdc++ headers.
 */
#ifndef LAKE_DEEPINFER_A5_BISHENG_STL_PAIR_SHIM_H
#define LAKE_DEEPINFER_A5_BISHENG_STL_PAIR_SHIM_H

#if defined(__cplusplus) && (__cplusplus >= 202002L) && defined(__clang__)
#  if defined(__cpp_concepts)
#    pragma push_macro("__cpp_concepts")
#    undef __cpp_concepts
#    define __cpp_concepts 0
#    include <utility>
#    pragma pop_macro("__cpp_concepts")
#  endif
#endif

#endif /* LAKE_DEEPINFER_A5_BISHENG_STL_PAIR_SHIM_H */
