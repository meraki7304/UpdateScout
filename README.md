# UpdateScout · Windows 软件更新检查

扫描 Windows 上已安装的软件，检查可用更新，并标注软件类型、发布者和更新来源。能可靠确认官方 GitHub 仓库及安装包时，优先使用 GitHub Releases；其余软件按已识别的来源检查。

## 下载

从 [GitHub Releases](https://github.com/meraki7304/UpdateScout/releases/latest) 下载 Windows x64 版。已发布的可执行文件仍沿用 `UpdateChecker` 文件名。

## 用 GitHub Actions 打包

在仓库的 **Actions → Build Windows EXE → Run workflow** 中选择 `main` 并启动。成功后，在该次运行的 **Artifacts** 下载 `UpdateChecker-windows-x64`，解压得到 EXE 和 SHA-256 校验文件。产物保留 14 天，不会自动覆盖正式 Release。
