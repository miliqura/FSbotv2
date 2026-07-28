# FSbot - 飞书 RPA 智能机器人

基于飞书 WebSocket 长连接的 RPA 智能助手，对接影刀大模型，提供品牌报表查询、Excel 批量需求评估、客户分析、AI 需求拆解、需求分析智能体对话、Markdown 转飞书云文档等能力。

## 技术栈

Python 3.13 · lark-oapi · PyMySQL · Playwright · openpyxl · requests（详见 `requirements.txt`）

## 目录结构

```
FSbot/
├── main.py              # 主入口：监听飞书事件，任务入队
├── task_worker.py       # 后台消费者：并发消费队列，串联各 Service
├── services/            # 业务服务层
├── utils/               # 基础设施层
├── requirements.txt     # 依赖清单
└── .gitignore
```

## 主要功能

| 任务                                | 触发方式   | 说明                                 |
| ----------------------------------- | ---------- | ------------------------------------ |
| 品牌报表 `report`                   | 输入品牌名 | 报表查询，查不到时私聊走意图识别兜底 |
| 批量需求评估 `parse_excel`          | 上传 Excel | 下载→评估→写回→询问是否生成正式报告  |
| 需求拆解 `ai_breakdown`             | 表单提交   | 单条需求 AI 拆解                     |
| 学习通知订阅 `lrn_notice_subscribe` | 菜单       | 按客户维度订阅 / 退订学习通知        |
| 客户分析 `customer_analysis`        | 菜单       | 选客户+模块，AI 多维分析             |
| 正式报告 `generate_formal_report`   | 询问卡片   | 生成并写入飞书云文档                 |
| Markdown 转云文档 `md_to_docx`      | 上传 .md   | 转飞书云文档并授权只读               |

## 快速开始

```bash
pip install -r requirements.txt
playwright install chromium
python main.py
```
