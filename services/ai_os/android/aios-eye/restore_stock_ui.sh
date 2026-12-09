#!/usr/bin/env bash
# Reversible restore script: clears AI_OS Eye default launcher & reinstalls removed stock packages on Note 4
set -euo pipefail
TARGET="${1:-192.168.8.229:5555}"
adb -s "$TARGET" shell "pm clear com.aios.eye || true"
adb -s "$TARGET" shell "pm install -r --user 0 /system/priv-app/TouchWizHome/TouchWizHome.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/tv.peel.smartremote-1/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /system/app/Amazon_Widget/Amazon_Widget.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.amazon.kindle-2/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /system/priv-app/Amazon_Shopping/Amazon_Shopping.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.amazon.mShop.android.shopping-1/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.audible.application-1/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.imdb.mobile-2/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.facebook.katana-2/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.instagram.android-1/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.slacker.radio-2/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/flipboard.app-2/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/flipboard.boxer.app-1/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /system/priv-app/HancomOfficeEditor/HancomOfficeEditor.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.sec.penup-2/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.sec.android.app.shealth-2/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /system/app/AccuweatherPhone2014_T_MMR/AccuweatherPhone2014_T_MMR.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /system/priv-app/SCloudService/SCloudService.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /system/priv-app/sCloudBackupAppMOSUpgrade/sCloudBackupAppMOSUpgrade.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /system/priv-app/SecVideo/SecVideo.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /system/app/GameOptimizer/GameOptimizer.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /system/priv-app/LLKAgent/LLKAgent.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.verizon.messaging.vzmsgs-2/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /system/priv-app/AVS/AVS.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.verizonmedia.go90.enterprise-1/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.vzw.hss.myverizon-2/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /system/priv-app/MyInfozone/MyInfozone.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.asurion.android.verizon.vms-2/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /system/priv-app/VzwSilentSSOEngine/VzwSilentSSOEngine.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.google.android.apps.plus-1/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.google.android.music-2/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.google.android.play.games-2/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.google.android.talk-2/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /data/app/com.google.android.videos-1/base.apk" || true
adb -s "$TARGET" shell "pm install -r --user 0 /system/priv-app/EasyLauncher2/EasyLauncher2.apk" || true
adb -s "$TARGET" shell "am start -n com.sec.android.app.launcher/com.android.launcher2.Launcher" || true
echo "Restored stock TouchWiz launcher and packages on $TARGET."
