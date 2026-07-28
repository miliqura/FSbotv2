
import logging
import json

logger = logging.getLogger("card")


class CardService:
    @staticmethod
    def build_shell(template: str, title: str, elements: list | None = None,
                    config: dict | None = None) -> dict:
        card = {
            "schema": "2.0",
            "header": {"template": template, "title": {"content": title, "tag": "plain_text"}},
            "body": {"elements": elements if elements is not None else []},
        }
        if config:
            card["config"] = config
        return card

    @staticmethod
    def build_guide_card(is_subscribed: bool) -> dict:
        """构建使用指南卡片，内含订阅/已订阅按钮"""
        if is_subscribed:
            sub_button = {
                "tag": "button",
                "text": {"content": "✅ 您已订阅", "tag": "plain_text"},
                "type": "default",
                "disabled": True,
                "value": {"action": "ignore"},
            }
        else:
            sub_button = {
                "tag": "button",
                "text": {"content": "🔔 立即订阅 AI 日报", "tag": "plain_text"},
                "type": "primary",
                "value": {"action": "subscribe_daily_news"},
            }

        elements = [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "欢迎使用智能小助手！你可以通过以下方式高效处理您的业务需求：",
                },
            },
            {"tag": "hr"},
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        "👉 **1. 直接发送内容**\n"
                        "• 发送 **品牌名**（如：华夏万卷）：自动查询生成可视化数据报表。\n"
                        "• 发送 **Excel 表**：AI 自动提取表格行需求，完成批量智能评估。\n"
                        "  ✨ 评估完成后可一键生成 **正式需求分析报告**（自动写入飞书云文档）。"
                    ),
                },
            },
            {
                "tag": "markdown",
                "content": (
                    "**📊 Excel 表头规范**（支持智能嗅探，含任一关键词即可）\n\n"
                    "| 维度 | 关键词 |\n"
                    "| :--- | :------------------------------------------------------------- |\n"
                    "| 部门 | `部门` / `所属部门` |\n"
                    "| 需求描述 | `业务场景描述` / `需求描述` / `场景描述` / `需求说明` |\n"
                    "| 人工耗时 | `每月人工耗时` / `月耗时` / `操作频率` |\n"
                    "| 涉及系统 | `涉及软件/系统` / `软件系统` / `相关系统` |"
                ),
            },
            {"tag": "hr"},
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        "👉 **2. 交互功能菜单**\n"
                        "🧩 **单需求步骤拆解**\n"
                        "　a. 需求拆解(AIFlow)：在表单中输入业务场景描述，点击提交给 AI 拆解为可执行子任务。\n"
                        "　b. 需求拆解(Skill)：*🚨new*点击菜单进入多轮对话模式，发送「状态」可查询、「退出」可结束会话。\n"
                        "🏢 **客户背景分析**：选择目标客户，AI 综合分析 7 维度数据生成深度报告。\n"
                        "📊 **工单汇总看板**：点击后直接跳转至看板页面。"
                    ),
                },
            },
            {"tag": "hr"},
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        "**3. 📰 专属 AI 日报推送**\n"
                        "每周一到周五 9:00 为您提炼行业前沿 AI 资讯、大模型等动态。"
                        "只需每天三分钟，保持对技术趋势的敏锐嗅觉！"
                    ),
                },
            },
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        "📖 **完整使用说明**\n"
                        "点击查看：[一个机器人 使用指南](https://ying-dao.feishu.cn/wiki/SgwAwV1i4iZMwgktBGMcgHdOn2d?from=from_copylink)"
                    ),
                },
            },
            {
                "tag": "column_set",
                "flex_mode": "none",
                "columns": [
                    {
                        "tag": "column",
                        "width": "auto",
                        "vertical_align": "top",
                        "elements": [sub_button],
                    }
                ],
            },
        ]
        return CardService.build_shell("blue", "🤖 RPA 智能小助手使用指南", elements)

    @staticmethod
    def build_agent_guide_card() -> dict:
        """需求分析智能体模式开启引导卡片（紫色 = 智能体模式标识）"""
        elements = [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "**你已进入需求分析智能体模式**，接下来发送的消息都会直接交给智能体分析。",
                },
            },
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        "• 直接输入需求描述，**支持多轮追问**，智能体会记住上下文\n"
                        "• 发送「退出」或 30 分钟不说话，自动结束本次会话\n"
                        "• 结束后再点菜单即可开启新一轮分析"
                    ),
                },
            },
            {
                "tag": "hr",
            },
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "💡 想回到普通品牌查询，发送「退出」即可。",
                },
            },
            {
                "tag": "column_set",
                "flex_mode": "none",
                "columns": [
                    {
                        "tag": "column",
                        "width": "auto",
                        "vertical_align": "top",
                        "elements": [
                            {
                                "tag": "button",
                                "text": {"content": "退出会话", "tag": "plain_text"},
                                "type": "default",
                                "value": {"action": "exit_agent_session"},
                            }
                        ],
                    }
                ],
            },
        ]
        return CardService.build_shell("purple", "🤖 需求分析模式已开启", elements)

    @staticmethod
    @staticmethod
    def build_agent_streaming_card(text: str, title: str = "🤖 需求分析") -> dict:
        elements = [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": text,
                },
            }
        ]
        return CardService.build_shell("purple", title, elements,
                                        config={"update_multi": True})

    @staticmethod
    def build_requirement_card() -> dict:
        """构建 AI 需求拆解表单卡片"""
        elements = [
            {
                "tag": "form",
                "name": "demand_form",
                "elements": [
                    {
                        "tag": "input",
                        "name": "requirement_input",
                        "placeholder": {
                            "content": "请详细描述您的业务场景或需求流程...",
                            "tag": "plain_text",
                        },
                    },
                    {
                        "tag": "button",
                        "name": "submit_btn",
                        "text": {"content": "提交给 AI 拆解", "tag": "plain_text"},
                        "type": "primary",
                        "action_type": "form_submit",
                    },
                ],
            }
        ]
        return CardService.build_shell("blue", "🤖 AI 需求拆解助手", elements)

    @staticmethod
    def build_customer_analysis_card(customer_options: list) -> dict:
        """构建客户背景分析表单卡片（第一步：选择客户 + 勾选模块 + 是否下载）"""
        elements = [
            {
                "tag": "form",
                "name": "customer_form",
                "elements": [
                    {
                        "tag": "select_static",
                        "name": "customer_name_input",
                        "placeholder": {
                            "content": "请选择要分析的目标客户...",
                            "tag": "plain_text",
                        },
                        "options": customer_options,
                    },
                    {"tag": "hr", "margin": "5px 0px"},
                    {
                        "tag": "checker",
                        "name": "mod_cust_info",
                        "checked": True,
                        "text": {"tag": "plain_text", "content": "客户基本信息"},
                    },
                    {
                        "tag": "checker",
                        "name": "mod_health",
                        "checked": True,
                        "text": {"tag": "plain_text", "content": "整体使用健康度"},
                    },
                    {
                        "tag": "checker",
                        "name": "mod_usage",
                        "checked": True,
                        "text": {"tag": "plain_text", "content": "账号和应用使用分析"},
                    },
                    {
                        "tag": "checker",
                        "name": "mod_ticket",
                        "checked": True,
                        "text": {"tag": "plain_text", "content": "在线工单信息"},
                    },
                    {
                        "tag": "checker",
                        "name": "mod_learning",
                        "checked": False,
                        "text": {"tag": "plain_text", "content": "学习健康度"},
                    },
                    {
                        "tag": "checker",
                        "name": "mod_risk",
                        "checked": False,
                        "text": {"tag": "plain_text", "content": "风险与机会识别"},
                    },
                    {
                        "tag": "checker",
                        "name": "mod_conclusion",
                        "checked": True,
                        "text": {"tag": "plain_text", "content": "结论与建议行动"},
                    },
                    {"tag": "hr", "margin": "5px 0px"},
                    {
                        "tag": "checker",
                        "name": "mod_downloadexcel",
                        "checked": False,
                        "text": {
                            "tag": "plain_text",
                            "content": "是否下载excel使用数据（即 BOSS 的数据导出）",
                        },
                    },
                    {"tag": "hr", "margin": "5px 0px"},
                    {
                        "tag": "button",
                        "name": "submit_customer_btn",
                        "text": {"content": "下一步", "tag": "plain_text"},
                        "type": "primary",
                        "action_type": "form_submit",
                    },
                ],
            }
        ]
        return CardService.build_shell("blue", "🏢 客户背景智能分析", elements)

    @staticmethod
    def build_lrn_notice_subscription_card(customer_options: list, subscribed_list: list = None) -> dict:

        subscribed_list = subscribed_list or []
        elements = [
            {
                "tag": "markdown",
                "content": "🔔 选择客户订阅学习通知，订阅后每周一至周五 9:30 发送通知；已订阅的客户可单独取消，互不影响。",
            },
        ]

        # 已订阅客户列表（每行：客户名 + 取消按钮）
        if subscribed_list:
            elements.append({
                "tag": "div",
                "text": {"tag": "plain_text", "content": f"✅ 已订阅（{len(subscribed_list)}）："},
            })
            for i, ent in enumerate(subscribed_list):
                elements.append({
                    "tag": "column_set",
                    "flex_mode": "none",
                    "columns": [
                        {
                            "tag": "column",
                            "width": "weighted",
                            "weight": 1,
                            "vertical_align": "top",
                            "elements": [
                                {"tag": "markdown", "content": f"• {ent}"}
                            ],
                        },
                        {
                            "tag": "column",
                            "width": "auto",
                            "vertical_align": "top",
                            "elements": [
                                {
                                    "tag": "button",
                                    "name": f"unsub_lrn_{i}",
                                    "text": {"content": "取消", "tag": "plain_text"},
                                    "type": "danger",
                                    "value": {"action": "lrn_notice_unsubscribe", "enterprise": ent},
                                }
                            ],
                        },
                    ],
                })

        # 订阅新客户表单
        elements.append({"tag": "hr", "margin": "8px 0px"})
        elements.append({
            "tag": "form",
            "name": "lrn_notice_form",
            "elements": [
                {
                    "tag": "select_static",
                    "name": "customer_name_input",
                    "placeholder": {
                        "content": "请选择要订阅学习通知的客户...",
                        "tag": "plain_text",
                    },
                    "options": customer_options,
                },
                {"tag": "hr", "margin": "5px 0px"},
                {
                    "tag": "button",
                    "name": "submit_lrn_sub_btn",
                    "text": {"content": "订阅学习通知", "tag": "plain_text"},
                    "type": "primary",
                    "action_type": "form_submit",
                    "value": {"action": "lrn_notice_subscribe"},
                },
            ],
        })
        return CardService.build_shell("blue", "🔔 学习通知订阅", elements)

    @staticmethod
    def build_customer_download_date_card(customer_name: str, selected_modules: list) -> dict:
        """构建客户分析第二步卡片（日期选择器 + 提交按钮）"""
        elements = [
            {
                "tag": "markdown",
                "content": (
                    f"**已选择客户：** {customer_name}\n\n"
                    "请选择需要下载使用数据的日期范围：\n"
                    "*‼️只能选择一年内到昨天之间的日期*"
                ),
            },
            {
                "tag": "form",
                "name": "customer_download_form",
                "elements": [
                    {
                        "tag": "date_picker",
                        "name": "start_date",
                        "placeholder": {
                            "tag": "plain_text",
                            "content": "请选择开始日期",
                        },
                    },
                    {
                        "tag": "date_picker",
                        "name": "end_date",
                        "placeholder": {
                            "tag": "plain_text",
                            "content": "请选择结束日期",
                        },
                    },
                    {
                        "tag": "button",
                        "name": "submit_download_btn",
                        "text": {
                            "content": "提交分析并下载",
                            "tag": "plain_text",
                        },
                        "type": "primary",
                        "action_type": "form_submit",
                        "value": {
                            "customer_name": customer_name,
                            "selected_modules": json.dumps(
                                selected_modules, ensure_ascii=False
                            ),
                        },
                    },
                ],
            },
        ]
        return CardService.build_shell("blue", "🏢 客户背景智能分析 — 选择日期范围", elements)

    @staticmethod
    def build_formal_report_working_card() -> dict:
        """正式报告"处理中"响应卡片"""
        elements = [
            {"tag": "markdown", "content": "⏳ 已收到您的请求，正在生成正式需求分析报告，请稍候..."},
            {
                "tag": "column_set",
                "flex_mode": "none",
                "columns": [
                    {
                        "tag": "column",
                        "width": "auto",
                        "vertical_align": "top",
                        "elements": [
                            {
                                "tag": "button",
                                "type": "default",
                                "disabled": True,
                                "text": {"content": "⏳ 处理中...", "tag": "plain_text"},
                            }
                        ],
                    }
                ],
            },
        ]
        return CardService.build_shell("blue", "📋 正式需求分析报告", elements)

    @staticmethod
    def build_formal_report_cancelled_card() -> dict:
        """正式报告"已取消"响应卡片"""
        elements = [
            {"tag": "markdown", "content": "已取消，如后续需要可重新上传 Excel 进行评估。"},
            {
                "tag": "column_set",
                "flex_mode": "none",
                "columns": [
                    {
                        "tag": "column",
                        "width": "auto",
                        "vertical_align": "top",
                        "elements": [
                            {
                                "tag": "button",
                                "type": "default",
                                "disabled": True,
                                "text": {"content": "✅ 已取消", "tag": "plain_text"},
                            }
                        ],
                    }
                ],
            },
        ]
        return CardService.build_shell("wathet", "📋 是否需要正式需求分析报告？", elements)

    @staticmethod
    def build_ai_breakdown_working_card(req_text: str) -> dict:
        """AI 需求拆解 —— 处理中灰色占位卡片"""
        elements = [
            {"tag": "markdown", "content": f"**您已锁定的需求内容：**\n> {req_text}"},
            {
                "tag": "column_set",
                "flex_mode": "none",
                "columns": [
                    {
                        "tag": "column",
                        "width": "auto",
                        "vertical_align": "top",
                        "elements": [
                            {
                                "tag": "button",
                                "type": "default",
                                "disabled": True,
                                "text": {"content": "⏳ 大模型深度分析与拆解中...", "tag": "plain_text"},
                            }
                        ],
                    }
                ],
            },
        ]
        return CardService.build_shell("blue", "⏳ 任务处理中", elements)

    @staticmethod
    def build_customer_analysis_working_card(customer_name: str) -> dict:
        """客户分析 —— 处理中灰色占位卡片"""
        elements = [
            {
                "tag": "markdown",
                "content": (
                    f"**🎯 目标客户：** {customer_name}\n\n"
                    "*💡 温馨提示：由于该客户包含多维度的运行明细与在线机器人数据，数据量较大，"
                    "AI 正在进行深度交叉分析。**预计需要 1~2 分钟，请您耐心稍候 ☕️***"
                ),
            },
            {
                "tag": "column_set",
                "flex_mode": "none",
                "columns": [
                    {
                        "tag": "column",
                        "width": "auto",
                        "vertical_align": "top",
                        "elements": [
                            {
                                "tag": "button",
                                "type": "default",
                                "disabled": True,
                                "text": {"content": "⏳ AI 正在疯狂查阅数据与撰写报告...", "tag": "plain_text"},
                            }
                        ],
                    }
                ],
            },
        ]
        return CardService.build_shell("blue", "⏳ 客户检索与分析中", elements)

    @staticmethod
    def build_ask_report_card(total_processed: int, chat_id: str, file_name: str, json_data_path: str) -> dict:
        """Excel 评估完成后的「是否需要正式报告」询问卡片"""
        elements = [
            {
                "tag": "markdown",
                "content": (
                    f"✅ Excel 批量评估已完成！共处理 {total_processed} 行需求。\n\n"
                    "如需生成一份结构完整的**正式需求分析报告**"
                    "（包含背景分析、优先级规划、实施路径建议等），请点击下方按钮。"
                ),
            },
            {
                "tag": "column_set",
                "flex_mode": "none",
                "columns": [
                    {
                        "tag": "column",
                        "width": "auto",
                        "elements": [
                            {
                                "tag": "button",
                                "text": {"content": "✅ 需要，生成正式报告", "tag": "plain_text"},
                                "type": "primary",
                                "value": {
                                    "action": "request_formal_report_yes",
                                    "chat_id": chat_id,
                                    "file_name": file_name,
                                    "json_data_path": json_data_path,
                                },
                            }
                        ],
                    },
                    {
                        "tag": "column",
                        "width": "auto",
                        "elements": [
                            {
                                "tag": "button",
                                "text": {"content": "🚫 不需要", "tag": "plain_text"},
                                "type": "default",
                                "value": {
                                    "action": "request_formal_report_no",
                                    "json_data_path": json_data_path,
                                },
                            }
                        ],
                    },
                ],
            },
        ]
        return CardService.build_shell("green", "📋 是否需要正式需求分析报告？", elements)