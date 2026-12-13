# Online Course Assistant

**Windows 网课助手 · 智慧树 / 超星学习通 / 智慧职教**

当前版本：**v1.1.6**。

[![最新版本](https://img.shields.io/github/v/release/LLL-svg-jpg/Online-Course-Assistant)](https://github.com/LLL-svg-jpg/Online-Course-Assistant/releases/latest)
![Windows x64](https://img.shields.io/badge/Windows-x64-0078D6)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB)

一款基于 Python、Playwright 和 Tkinter 的桌面学习辅助工具，提供多账号登录、按课程地址绑定账号、视频播放、课件阅读和部分 AI 答题辅助。

A Windows online course assistant for Zhihuishu, Chaoxing and ICVE, with per-course accounts, isolated browser sessions and optional AI answer assistance.

**[下载 Windows 版](https://github.com/LLL-svg-jpg/Online-Course-Assistant/releases/latest)** · [快速开始](#快速开始) · [支持范围](#支持范围) · [问题反馈](https://github.com/LLL-svg-jpg/Online-Course-Assistant/issues)

## 能做什么

- **多账号管理**：每条课程地址选择对应账号，切换时隔离登录会话。
- **课程播放与课件阅读**：支持部分课程章节目录首页和视频播放页，可调倍速、静音。
- **登录等待控制**：登录或验证超时后跳过当前地址，继续下一条；可随时停止。
- **可选 AI 答题**：可配置服务商、接口和模型，配合本地题库辅助部分题目流程。
- **智慧树学习计划**：按课程规则安排每日学习或复习，可选 AI 课程提问与回答。
- **本机保存**：配置、登录状态、题库和日志保存在本机。
- **手动更新**：在“设置 → 关于”检查正式版本，选择更新后在原 EXE 目录安装并保留本机数据。

## 快速开始

1. 在 [Releases](https://github.com/LLL-svg-jpg/Online-Course-Assistant/releases/latest) 下载对应版本的 `OnlineCourseAssistant-v版本号-windows-x64.zip`。
2. 完整解压，运行 `OnlineCourseAssistant.exe`。保留同目录的 `_internal`，电脑需要安装 **Chrome 或 Edge**，无需安装 Python。
3. 在“课程”页粘贴课程章节目录首页或视频播放页的完整地址，每行一个。平台按地址自动识别。
4. 点击“新增”填写账号名称、登录账号和密码，在每条地址右侧选择账号；也可留空凭据，使用浏览器手动登录。
5. 点击“保存配置”，再点击“开始刷课”。结束时点击“停止”。

- 登录与验证等待时限：在“设置 → 运行”中调整，验证时可按设置响铃。
- AI 功能：需自行配置 API Key，服务商调用可能收费。
- 题库导入：在“设置 → 本地题库”选择 XLSX、CSV、TSV、JSON 或结构化 TXT，核对字段和答案后导入。原文件保留。
- 每轮运行结束时，运行日志汇总题库命中、AI 调用、超时、选项匹配失败和服务商报告的 Token。

## 支持范围

| 平台 | 已适配的主要流程 |
| --- | --- |
| 智慧树 / 知到（Zhihuishu） | 共享课、融合课及部分 AI 智慧课程；视频、PPT/PDF、弹题、随堂练习、掌握度和部分作业测评 |
| 超星学习通（Chaoxing） | 新旧课程目录、多任务与多卡片；视频/音频、文档/PPT、部分作业、章节测验及独立考试 |
| 智慧职教（ICVE） | 学习空间、AI 课、MOOC、学习中心与资源库等已适配页面；视频/音频、部分课件及作业测评 |

- **页面要求**：填写具体课程或资源地址，仅支持已适配的页面结构。
- **答题规则**：独立测试无 AI Key 且无题库参考时保留题目；平时测试答完可自动提交，正式考试仅由用户手动交卷。
- **答题开关**：关闭“启用自动答题”可停用自动作答，弹题答错重试另有独立开关。
- **人工处理**：未知验证、未识别的阅读器、直播、仿真、数字教材及 `study/v2` 等页面。
- **完成与计分**：播放、提交或问答发布成功不等于已计分，最终以平台记录为准。
- **验证范围**：新增页面已做离线检查，未覆盖所有学校的真实课程。

已知界面问题：切换字号偶有短暂重绘；部分启动中关于页的依赖检查按钮可能漏绘。

## 配置与升级

**智慧树计划**（设置 → 智慧树计划，默认关闭）

- **每日学习**：按课程成绩分析中的时长、天数规则执行，仅累计视频实际播放时间。
- **次日继续**：达标后可等待至北京时间次日 09:00，或次日手动开始；等待时需保持电脑及软件运行。
- **课程问答**：需启用 AI 并配置 Key；提问、回答各默认 5 条，可调为 1～50 条，自动去重并核对发布记录。
- **计划记录**：按账号、课程和日期保存，重启不重复累计；学习周期结束后停止。

**本机数据**

| 位置 | 内容 |
| --- | --- |
| `config.toml` | 账号、课程地址、界面与运行设置 |
| `runtime/` | 登录状态、本地题库、学习记录和日志 |

这些文件可能含有明文凭据，**只留本机，请勿上传或分享**。公开源码与下载包不包含个人配置和运行数据。

**升级方式**

- **程序内更新**：打开“设置 → 关于 → 检查更新”，确认后校验并安装，保留配置与记录。
- **备份与回退**：旧程序及更新结果保存在 `runtime/updates/`，替换失败时回退。
- **手动升级**：退出旧版，将新版解压到新目录，再按需复制 `config.toml` 和 `runtime/`，保留旧版便于回退。
- **源码用户**：手动更新源码，不能用 EXE 更新包覆盖源码目录。

## 常见问题

**“默认账号”的账号密码是什么？**

没有内置账号或密码。“默认账号”是旧配置的兼容名称；请选择账号后填写凭据并保存。

**能粘贴平台的总课程列表地址吗？**

请使用某门课程的章节目录首页或播放页。平台总课程列表与课程首页是不同页面，当前不能将任意平台首页自动转换成学习任务。

**为什么出现验证后仍需要我操作？**

验证类型和平台策略会变化。自动处理不覆盖所有情况，可在等待时限内手动完成；验证控件消失也不单独代表认证成功。

## 源码运行

需要 Python 3.11 或更高版本，以及 Chrome 或 Edge：

```powershell
$env:PYTHONUTF8 = '1'
python -m pip install -r requirements.txt
python OnlineCourseAssistant.pyw
```

`安装依赖.bat` 仅用于源码环境，不能修复缺少内部依赖的 EXE。完整发布构建依赖维护者本机测试资料，测试和交接材料不公开分发。

## 反馈与第三方说明

在 [Issues](https://github.com/LLL-svg-jpg/Online-Course-Assistant/issues) 中说明软件版本、平台、复现步骤和预期结果。请先去除账号、课程地址、密码、API Key 与个人学习记录。

第三方轨迹参考实现的来源和许可见 [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt)。
