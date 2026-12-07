# AGENTS.md

## 输出风格

解释和总结默认接近 ASD-STE100（简化技术英语）风格：

- 短句，一句只说一个意思。
- 用主动语态。
- 同一个词始终只表示同一个意思。
- 不要客套、夸赞和多余解释。

不用严格遵守规范，做到约 80% 即可。

## 开发入口与验收

- 开始前运行 `git rev-parse --show-toplevel`、`git remote -v`、`git branch --show-current`、`git rev-parse HEAD` 和 `git status --short`。先确认目录、远端、分支、提交和已有改动，再写代码。
- 公开开发以 `topboyshen/ai-rss-filter-public` 最新核实的 `origin/master` 为基线。每个任务用独立工作树或检出。不要在主目录叠加任务，不要清掉别人的改动。JD 发布候选使用独立目录；公开库合并不代表 JD 上线。
- 明确选择项目依赖环境的 CPython 3.11，先运行该解释器的 `--version`。不要依赖系统默认的 `python3`。按仓库依赖文件安装，不改全局 Python。
- Mac 上用干净的独立检出跑与改动相关的回归。发布脚本的本地快测用现有 `scripts/run-release-tests.sh focused`；通过 `AI_FILTER_TEST_PYTHON` 指定 Python 3.11 的绝对路径。使用合成测试数据，不载入生产密钥，不调用付费模型。
- 分开报告 Mac 快测、公开 PR 的 CI 和 JD 发布门禁。JD 只认 **同一候选 SHA** 在隔离 Linux amd64 上的正式门禁回执。不用 Mac 结果代替，不为通过而调低覆盖率或放宽超时。
- 交付时记录检出目录、分支、完整 SHA、Python 版本、实跑命令与结果。未提交、未推送、未合并、未上线分别注明。
