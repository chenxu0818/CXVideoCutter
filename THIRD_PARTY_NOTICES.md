# 第三方组件说明

本仓库随源码附带以下预编译二进制，仅供 CI 打包 CXVideoCutter 使用：

- `build_tools/ffmpeg-install/bin/ffmpeg.exe` / `ffprobe.exe`（Windows x64）
- `build_tools/arm64/ffmpeg-install/bin/ffmpeg.exe` / `ffprobe.exe`（Windows ARM64）

v1.2.3 起，Windows x64 与 ARM64 的 FFmpeg 以 `--enable-gpl --enable-version3`（不含
`libx264`、不含任何音视频重编码编码器）编译，仅保留无损剪辑、探测与缩略图抽帧所需能力，
因此遵循 FFmpeg 的 GPLv3 许可，不再涉及 libx264 的额外许可义务。将这些二进制随最终产品
分发时，请确保：

1. 随产品提供对应源码获取方式或书面要约；
2. 保留 FFmpeg 的版权与许可声明；
3. 遵守 GPLv3 的其他分发要求。

macOS 构建下载外部预编译的 FFmpeg / ffprobe，其许可以其发布方声明为准。
