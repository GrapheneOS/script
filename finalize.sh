#!/bin/bash

set -o errexit -o nounset -o pipefail

source "$(dirname ${BASH_SOURCE[0]})/common.sh"

[[ $# -eq 0 ]] || user_error "expected no arguments"
[[ -n ${TARGET_PRODUCT:-} ]] || user_error "expected TARGET_PRODUCT in the environment"
[[ -n ${BUILD_NUMBER:-} ]] || user_error "expected BUILD_NUMBER in the environment"
[[ -n ${OUT:-} ]] || user_error "expected OUT in the environment"
[[ -n ${ANDROID_HOST_OUT:-} ]] || user_error "expected ANDROID_HOST_OUT in the environment"

readonly out_dir=${OUT%/target/product/*}

readonly combined_ninja=$out_dir/combined-$TARGET_PRODUCT.ninja
[[ -f $combined_ninja ]] || user_error "$combined_ninja is missing, $TARGET_PRODUCT has to be built first"

if grep -q "^subninja .*/build-$TARGET_PRODUCT\.ninja$" "$combined_ninja"; then
    otatools="${ANDROID_HOST_OUT}/obj/ETC/otatools-packagelinux_glibc_x86_64_intermediates/otatools-packagelinux_glibc_x86_64"
    target_files="$OUT/obj/PACKAGING/target_files_intermediates/$TARGET_PRODUCT-target_files.zip"
else
    # Soong-only build
    readonly intermediates=$out_dir/soong/.intermediates
    otatools="$intermediates/build/make/tools/otatools_package/otatools-package/linux_glibc_x86_64/gen/otatools.zip"
    # the name of the directory that is matched by the wildcard depends on the CPU variant of the device
    target_files=("$intermediates/build/soong/fsgen/${TARGET_PRODUCT}_generated_device"/*/target_files.zip)
    [[ ${#target_files[@]} -eq 1 && -f $target_files ]] ||
        user_error "expected a single target files package, got: ${target_files[*]}"
fi

readonly releases=releases/$BUILD_NUMBER
mkdir -p $releases
cp "${otatools}" "$releases/$TARGET_PRODUCT-otatools.zip"
cp "$target_files" "$releases/$TARGET_PRODUCT-target_files.zip"
