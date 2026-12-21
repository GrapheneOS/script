#!/bin/bash

set -o errexit -o pipefail

source "$(dirname ${BASH_SOURCE[0]})/common.sh"

[[ $# -eq 2 ]] || user_error "expected two arguments: DEVICE BUILD_NUMBER"

chrt -b -p 0 $$

DEVICE=$1
BUILD_NUMBER=$2

PERSISTENT_KEY_DIR=keys/$DEVICE
RELEASE_OUT=releases/$BUILD_NUMBER/release-$DEVICE-$BUILD_NUMBER

# decrypt keys in advance for improved performance and modern algorithm support
KEY_DIR=$(mktemp -d /dev/shm/generate-release.XXXXXXXXXX)
trap "rm -rf \"$KEY_DIR\" && rm -f \"$PWD/$RELEASE_OUT/keys\"" EXIT
cp "$PERSISTENT_KEY_DIR"/* "$KEY_DIR"

OLD_PATH="$PATH"
export PATH="$PWD/prebuilts/build-tools/linux-x86/bin:$PATH"
export PATH="$PWD/prebuilts/build-tools/path/linux-x86:$PATH"

TARGET_FILES=$DEVICE-target_files.zip
TARGET_FILES_INPUT=$PWD/releases/$BUILD_NUMBER/$TARGET_FILES

rm -rf $RELEASE_OUT
mkdir -p $RELEASE_OUT
# note that "tmp" dir is used and deleted by device/common/generate-factory-images-common.sh
export TMPDIR=$(realpath $RELEASE_OUT)/tmpdir
mkdir -p $TMPDIR
unzip releases/$BUILD_NUMBER/$DEVICE-otatools.zip -d $RELEASE_OUT
cd $RELEASE_OUT
# make soong ignore Android.bp from unpacked otatools to avoid breaking subsequent builds
touch .find-ignore

# decrypt-keys from the unpacked otatools.zip is used, it runs the OpenSSL that is included there
script/decrypt-keys "$KEY_DIR"

# reproducible key path for otacerts.zip
ln -s "$KEY_DIR" keys
KEY_DIR=keys

export PATH="$PWD/bin:$PATH"

source device/common/clear-factory-images-variables.sh
unset AVB_ALGORITHM FASTBOOT_MAX_DOWNLOAD_SIZE GSCFIRMWARESRC OTA_ARGS STOCK_APEXES
load_release_env $TARGET_FILES_INPUT
[[ -n ${AVB_ALGORITHM:-} ]] || user_error "AVB_ALGORITHM is not set in $TARGET_FILES_INPUT"
[[ -n ${BOOTLOADER:-} ]] || user_error "BOOTLOADER is not set in $TARGET_FILES_INPUT"
[[ -n ${FASTBOOT_MAX_DOWNLOAD_SIZE:-} ]] || user_error "FASTBOOT_MAX_DOWNLOAD_SIZE is not set in $TARGET_FILES_INPUT"
[[ -v STOCK_APEXES ]] || user_error "STOCK_APEXES is not set in $TARGET_FILES_INPUT"

BUILD=$BUILD_NUMBER
VERSION=$BUILD_NUMBER
DEVICE=$1
PRODUCT=$DEVICE

AVB_PKMD="$KEY_DIR/avb_pkmd.bin"

if [[ -f "$KEY_DIR/apex.pem" ]]; then
    APEX_PAYLOAD_KEY="$KEY_DIR/apex.pem"
else
    APEX_PAYLOAD_KEY="$KEY_DIR/avb.pem"
fi

# stock OS APEXes included by adevtool
STOCK_APEX_ARGS=()
for apex in $STOCK_APEXES; do
    STOCK_APEX_ARGS+=(--extra_apks $apex="$KEY_DIR/releasekey" --extra_apex_payload_key $apex="$APEX_PAYLOAD_KEY")
done

sign_target_files_apks -o -d "$KEY_DIR" --avb_vbmeta_key "$KEY_DIR/avb.pem" --avb_vbmeta_algorithm $AVB_ALGORITHM \
    --extra_apks com.android.adbd.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.adbd.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks AdServicesApk.apk="$KEY_DIR/releasekey" \
    --extra_apks com.android.adservices.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.adservices.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.apex.cts.shim.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.apex.cts.shim.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.appsearch.apk.apk="$KEY_DIR/releasekey" \
    --extra_apks com.android.appsearch.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.appsearch.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.art.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.art.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.art.debug.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.art.debug.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks Bluetooth.apk="$KEY_DIR/bluetooth" \
    --extra_apks com.android.bt.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.bt.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.cellbroadcast.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.cellbroadcast.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.compos.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.compos.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.configinfrastructure.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.configinfrastructure.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.conscrypt.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.conscrypt.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.crashrecovery.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.crashrecovery.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.devicelock.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.devicelock.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.extservices.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.extservices.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.hardware.biometrics.face.virtual.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.hardware.biometrics.face.virtual.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.hardware.biometrics.fingerprint.virtual.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.hardware.biometrics.fingerprint.virtual.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.hardware.cas.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.hardware.cas.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks HealthConnectBackupRestore.apk="$KEY_DIR/releasekey" \
    --extra_apks HealthConnectController.apk="$KEY_DIR/releasekey" \
    --extra_apks com.android.healthfitness.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.healthfitness.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.i18n.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.i18n.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.ipsec.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.ipsec.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.media.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.media.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.media.swcodec.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.media.swcodec.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.mediaprovider.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.mediaprovider.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.neuralnetworks.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.neuralnetworks.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.nfcservices.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.nfcservices.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.npumanager.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.npumanager.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks FederatedCompute.apk="$KEY_DIR/releasekey" \
    --extra_apks com.android.ondevicepersonalization.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.ondevicepersonalization.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.os.statsd.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.os.statsd.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks SafetyCenterResources.apk="$KEY_DIR/releasekey" \
    --extra_apks com.android.permission.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.permission.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.profiling.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.profiling.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.resolv.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.resolv.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.rkpd.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.rkpd.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.runtime.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.runtime.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.scheduling.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.scheduling.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.sdkext.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.sdkext.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks TelecomServiceResources.apk="$KEY_DIR/releasekey" \
    --extra_apks TelecomUi.apk="$KEY_DIR/releasekey" \
    --extra_apks com.android.telephonycore.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.telephonycore.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks ServiceConnectivityResources.apk="$KEY_DIR/releasekey" \
    --extra_apks com.android.tethering.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.tethering.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.tzdata.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.tzdata.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.uprobestats.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.uprobestats.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks ServiceUwbResources.apk="$KEY_DIR/releasekey" \
    --extra_apks com.android.uwb.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.uwb.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks com.android.virt.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.virt.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks WebAppService.apk="$KEY_DIR/releasekey" \
    --extra_apks com.android.webapp.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.webapp.apex="$APEX_PAYLOAD_KEY" \
    --extra_apks OsuLogin.apk="$KEY_DIR/releasekey" \
    --extra_apks ServiceWifiResources.apk="$KEY_DIR/releasekey" \
    --extra_apks WifiDialog.apk="$KEY_DIR/releasekey" \
    --extra_apks com.android.wifi.apex="$KEY_DIR/releasekey" \
    --extra_apex_payload_key com.android.wifi.apex="$APEX_PAYLOAD_KEY" \
    "${STOCK_APEX_ARGS[@]}" \
    $TARGET_FILES_INPUT $TARGET_FILES

ota_from_target_files -k "$KEY_DIR/releasekey" $OTA_ARGS $TARGET_FILES \
    $DEVICE-ota_update-$BUILD_NUMBER.zip
script/generate-metadata $DEVICE-ota_update-$BUILD_NUMBER.zip

img_from_target_files $TARGET_FILES $DEVICE-img-$BUILD_NUMBER.zip

source device/common/generate-factory-images-common.sh

INSTALL_DIR=$DEVICE-install-$BUILD_NUMBER
fastboot -S "$FASTBOOT_MAX_DOWNLOAD_SIZE" optimize-factory-image "$DEVICE-factory-$BUILD_NUMBER.zip" "$INSTALL_DIR"
soong_zip -o "$INSTALL_DIR.zip" -C . -D "$INSTALL_DIR"
rm -r -- "$INSTALL_DIR"

if [[ -f "$KEY_DIR/id_ecdsa" ]]; then
    export PATH="$OLD_PATH"
    ssh-keygen -Y sign -n "factory images" -f "$KEY_DIR/id_ecdsa" "$INSTALL_DIR.zip"
fi
