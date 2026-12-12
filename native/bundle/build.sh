#!/bin/sh
# build.sh <SDK public/> <wasmtime c-api folder> <x64|aarch64> <out.zip> [version]   (Ubuntu 24.04 g++)
# Only include/, lib/oss.celix and bin/oss.celix of the realtime SDK are needed (tools/rt_deps.sh)
set -e
SDK=$1; WT=$2/min; P=ubuntu24-gcc-$3; OUT=$4; V=${5:-0.0.0}; D=$(mktemp -d); H=$(cd "$(dirname "$0")" && pwd)
case $3 in aarch64) CXX=aarch64-linux-gnu-g++;; *) CXX=g++;; esac
I=""; for i in $SDK/include/oss.celix/celix/*/ $SDK/include/oss.celix $SDK/include/comm.datalayer $SDK/include/common.scheduler $SDK/include/oss.flatbuffers $SDK/include/flatbuffers; do I="$I -I$i"; done
$CXX -std=c++20 -O2 -g -Wall -fPIC -fno-rtti -fno-gnu-unique -fvisibility=hidden -shared $I -I$WT/include -o $D/libecat_sim_rt.so $H/rt.cpp \
  $WT/lib/libwasmtime.a $SDK/lib/oss.celix/$P/libcelix_dependency_manager_cxx_static.a -L$SDK/bin/oss.celix/$P -lcelix_framework -lcelix_utils \
  -Wl,--exclude-libs,ALL -Wl,--allow-shlib-undefined -lpthread -ldl -lm
mkdir $D/META-INF
printf 'Manifest-Version: 1.0\nBundle-SymbolicName: ecat_sim_rt\nBundle-Name: ecat-sim-rt\nBundle-Version: %s\nBundle-Description: EtherCAT Simulator realtime part\nBundle-Activator: libecat_sim_rt.so\nPrivate-Library: libecat_sim_rt.so\nImport-Library: \nExport-Library: \n' "$V" > $D/META-INF/MANIFEST.MF
rm -f "$OUT"; (cd $D && python3 -c "
import zipfile,sys
z=zipfile.ZipFile(sys.argv[1],'w',zipfile.ZIP_DEFLATED)
for f in ('META-INF','META-INF/MANIFEST.MF','libecat_sim_rt.so'): z.write(f)   # Celix wants the folder entry" "$OUT"); rm -r $D
