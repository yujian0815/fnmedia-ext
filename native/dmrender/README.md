# dmrender —— 飞牛播放器（Flutter）原生弹幕层注入器

目标：不改 Flutter AOT（`libapp.so` 无法加 UI），在 **原生渲染层** 拦截画面输出，把弹幕画在视频之上。

## 原理

1. Java 层（smali 补丁）：`Lcom/trim/media/App;->onCreate()` 开头
   `System.loadLibrary("dmrender")`（try/catch Throwable，失败不影响 App）。
2. `libdmrender.so` 的 constructor 起一个线程，等 `libijksdl.so` 被加载（播放开始时）。
3. 用 `dl_iterate_phdr` + `PT_DYNAMIC` 解析 `libijksdl.so` 的 `.rela.plt`，
   把三个导入符号的 GOT 槽改成本库函数：
   - `eglSwapBuffers`（GL 渲染路径，SurfaceTexture/Surface 都走）
   - `ANativeWindow_lock` / `ANativeWindow_unlockAndPost`（软件渲染路径）
4. 钩子里先调原函数：在 `eglSwapBuffers` 里用 GLES2 画测试图案；在 `lock` 之后直接写 `ANativeWindow_Buffer.bits`。
5. 探针阶段用「顶部左右移动的红色小条」+ 两条 Toast 证明注入是否生效。

## 目录

| 文件 | 作用 |
| --- | --- |
| `src/dm.h` | 日志（logcat + `/sdcard/Android/data/com.trim.media/files/dmrender.log`）、`dm_now_ms` |
| `src/elfhook.c` | `dm_patch_got` / `dm_dlsym_in` / `dm_wait_loaded` |
| `src/gl.c` | GLES2 测试条（第二阶段换成文字渲染） |
| `src/win.c` | ANativeWindow 软件缓冲测试条 |
| `src/main.c` | 构造、等待 so、装钩子、Toast |

## 构建

```bash
NDK=/vol1/1000/Ai工作区/.work/apk113/tools/android-ndk-r26d/toolchains/llvm/prebuilt/linux-x86_64/bin
$NDK/aarch64-linux-android24-clang -shared -fPIC -O2 -o libdmrender.so src/*.c \
  -llog -lEGL -lGLESv2 -landroid -ldl -lm
```

打补丁包见 `/vol1/1000/Ai工作区/.work/apk113/build.sh`（unzip 官方 APK → 换 `classes.dex` + 放 `lib/arm64-v8a/libdmrender.so` → `zipalign -p 4` → `apksigner` 自签）。

## 已验证（静态）

- `libijksdl.so` 里 `eglSwapBuffers` / `ANativeWindow_lock` / `ANativeWindow_unlockAndPost`
  都是 `.rela.plt` 的 `R_AARCH64_JUMP_SLOT`，GOT 可写。
- 补丁 dex 可反汇编回读，`loadLibrary("dmrender")` 在 `App.onCreate` 首行。
- 补丁包 v2/v3 签名通过，`zipalign -c -p 4` 通过。

## 已知限制

- 只有 arm64-v8a 注入（armeabi-v7a 未打）。
- 签名变了：必须先卸载官方版（本地设置丢失，服务端账号数据在）。
- 若播放器走 **exo/MediaCodec 直出**（不经 libijksdl），钩子不会触发——探针 Toast 能区分。
- 官方每次升级都要重新打补丁。
