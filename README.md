# UpdateScout · Windows 软件更新检查

扫描 Windows 上已安装的软件，检查可用更新，并标注软件类型、发布者和更新来源。能可靠确认官方 GitHub 仓库及安装包时，优先使用 GitHub Releases；其余软件按已识别的来源检查。

## 下载

从 [GitHub Releases](https://github.com/meraki7304/UpdateScout/releases/latest) 下载 Windows x64 版。已发布的可执行文件仍沿用 `UpdateChecker` 文件名。

## GitHub Actions：测试、打包和发布

- 推送普通分支：只跑 Windows 测试，不生成 EXE，也不创建 Release。
- 从 `main` 的提交推送正式版本标签（如 `v2.0.1`）：测试通过后打包 Windows x64 EXE，并在该标签的 Release 上传 `UpdateScout.exe` 和 SHA-256 校验文件。不会覆盖已存在的 Release。
- 想先试包：在 **Actions → Build Windows EXE → Run workflow** 中选分支。构建完成后，从 **Artifacts** 下载 `UpdateScout-windows-x64`（保留 14 天）。手动运行不会发布 Release。
