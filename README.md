# surveycore-py

[![Python](https://img.shields.io/badge/python-3.13.3-3776AB?logo=python&logoColor=white)](https://www.python.org/downloads/release/python-3133/)
[![Async](https://img.shields.io/badge/async-httpx-2C5BB4?logo=python&logoColor=white)](https://www.python-httpx.org/async/)
[![selectolax](https://img.shields.io/badge/html%20parser-selectolax-FF6F61?logo=python&logoColor=white)](https://github.com/rushter/selectolax)
[![Ruff](https://img.shields.io/badge/lint-Ruff-D7FF64?logo=ruff&logoColor=white)](https://docs.astral.sh/ruff/)
[![ty](https://img.shields.io/badge/types-ty-D7FF64?logo=ty&logoColor=white)](https://docs.astral.sh/ty/)

[![Release](https://img.shields.io/github/v/release/SurveyController/surveycore-py?logo=github&logoColor=white)](https://github.com/SurveyController/surveycore-py/releases)
[![CI](https://github.com/SurveyController/surveycore-py/actions/workflows/ci.yml/badge.svg)](https://github.com/SurveyController/surveycore-py/actions/workflows/ci.yml)

纯 HTTP 异步提交问卷的 Python 工具包，支持问卷星、腾讯问卷、 Credamo 见数三大平台

> [!CAUTION]
>
> **本项目仅供技术学习，及用于已授权问卷的测试。严禁用于污染他人问卷数据！**

## 支持平台

- [x] 问卷星
- [x] 腾讯问卷
- [x] Credamo 见数
- [ ] 其他平台（欢迎贡献）

| 平台 | 问卷星 | 腾讯问卷 | Credamo（见数） |
| --- | --- | --- | --- |
| 问卷二维码解析 | ✅ | ✅ | ✅ |
| Excel 反填 | ✅ | ❌ | ❌ |
| 自定义答案比例 | ✅ | ✅ | ✅ |
| 随机/指定ip地区 | ✅ | ✅ | ✅ |
| 模拟作答设备 | ✅ | ✅ | ✅ |
| 指定作答时长 | ✅ | ✅ | ✅ |
| 指定作答日期 | ❌ | ❌ | ✅ |
| AI 主观题作答 | ✅ | ✅ | ✅ |

## 准备

### 环境要求

- Python 3.11+ （推荐 Python 3.15.3）

### 安装

[![uv](https://img.shields.io/badge/managed%20with-uv-DE5FE9?logo=astral&logoColor=white)](https://docs.astral.sh/uv/)

```bash
uv add surveycore-py
```

或

![pip](https://img.shields.io/badge/managed%20with-pip-3776AB?logo=pypi&logoColor=white)

```bash
python -m pip install surveycore-py
```

## 示例

### 解析问卷

示例：

```python
import asyncio

import httpx

from surveycore import SurveyClient


async def main() -> None:
    async with httpx.AsyncClient() as http_client:
        client = SurveyClient(http_client)
        survey = await client.parse("https://www.wjx.cn/vm/example.aspx")
        print(survey.title)
        print(survey.questions)


asyncio.run(main())
```

### 运行提交任务

示例：

```python
import asyncio

import httpx

from surveycore import RunConfig, SurveyClient


async def main() -> None:
    config = RunConfig(
        url="https://www.wjx.cn/vm/example.aspx",
        target=3,
        concurrency=2,
    )

    async with httpx.AsyncClient() as http_client:
        client = SurveyClient(http_client)
        async for result in client.run(config):
            print(result.attempt, result.success, result.error)


asyncio.run(main())
```

## 贡献者

感谢以下贡献者对本项目的支持：

<div style="display: flex; gap: 10px;">
  <a href="https://github.com/Quchaosheng">
    <img src="https://github.com/Quchaosheng.png" width="50" height="50" alt="Quchaosheng" style="border-radius: 50%;" />
  </a>
</div>

## 鸣谢

| 项目 | 许可 | 说明 |
| --- | --- | --- |
| [WinzarH/LikertMakeR](https://github.com/WinzarH/LikertMakeR) | MIT | 信度算法参考 |
| [cran/GenOrd](https://github.com/cran/GenOrd) | GPL-3.0 | 相关性可行范围设计参考 |
| [EducationalTestingService/factor_analyzer](https://github.com/EducationalTestingService/factor_analyzer) | GPL-2.0 | 效度算法参考 |
| [WhiteNightShadow/hello_js_reverse_skill](https://github.com/WhiteNightShadow/hello_js_reverse_skill) | Apache-2.0 | Web 逆向技能 |

## GPL-3.0 License

您有权免费使用、修改和分发该软件。

但若将程序或其衍生作品对外发布，则**必须同样以 [`GPL-3.0`](LICENSE) 许可开源，完整公开所有修改后的源代码，并保留原始版权声明与免责条款**，确保所有使用者都能平等地获得并回馈软件的自由，而不论其分发方式为何。
