import re
import json
import uuid
import openpyxl
import logging
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

logger = logging.getLogger("excel")

class ExcelService:
    OUTPUT_COLUMNS = ["可行性判断", "优先级建议", "待确认问题", "推荐课程"]

    def __init__(self):
        self.target_fields_map = {
            "industry": ["部门", "所属部门"],
            "requirement_desc": ["业务场景描述", "业务场景", "场景描述", "需求描述", "需求说明"],
            "data_volume": ["每月人工耗时", "人工耗时", "月耗时", "耗时","操作频率"],
            "systems": ["涉及软件/系统", "软件系统", "相关系统", "涉及系统"]
        }
        self.all_keywords = [kw for kws in self.target_fields_map.values() for kw in kws]
        # 正式报告用到的额外字段嗅探（不存在列则不显示）
        self.report_extra_fields = {
            "proposer": ["提出人", "提交人", "申请人", "需求提出人", "创建人"],
            "ability_module": ["能力模块", "涉及模块", "相关模块", "能力"],
        }
        logger.info("📊 [Excel] 数据处理服务已初始化 (支持智能表头嗅探)...")

    def _find_header_row(self, ws) -> int:
        for r in range(1, min(ws.max_row + 1, 20)):
            row_vals = [str(cell.value).strip() for cell in ws[r] if cell.value is not None]
            if any(kw in val for val in row_vals for kw in self.all_keywords):
                return r
        return 1

    @staticmethod
    def _find_field_value(ws, row_idx: int, col_map: dict, keywords: list, default: str = "暂不清楚") -> str:

        for kw in keywords:
            if kw in col_map:
                val = ws.cell(row=row_idx, column=col_map[kw]).value
                if val and str(val).strip():
                    return str(val).strip()
            else:
                for cname, cidx in col_map.items():
                    if kw in str(cname):
                        val = ws.cell(row=row_idx, column=cidx).value
                        if val and str(val).strip():
                            return str(val).strip()
        return default

    @staticmethod
    def _find_col_by_field(col_map: dict, field_keywords: dict, field_name: str) -> int | None:

        for kw in field_keywords.get(field_name, []):
            if kw in col_map:
                return col_map[kw]
            for cname, cidx in col_map.items():
                if kw in str(cname):
                    return cidx
        return None

    def _check_output_columns_present(self, col_map: dict) -> bool:
        indices = []
        for col_name in self.OUTPUT_COLUMNS:
            if col_name not in col_map:
                return False
            indices.append(col_map[col_name])
        # 校验顺序
        for i in range(1, len(indices)):
            if indices[i] <= indices[i - 1]:
                return False
        # 校验连续
        for i in range(1, len(indices)):
            if indices[i] - indices[i - 1] != 1:
                return False
        return True

    def extract_excel_data(self, excel_file_path: str) -> tuple:

        logger.info("📂 [Excel] 正在解析文件: %s", excel_file_path)
        wb = openpyxl.load_workbook(excel_file_path)
        try:
            ws = wb.active

            header_row_idx = self._find_header_row(ws)
            logger.info("🎯 [Excel] 成功定位表头所在行: 第 %s 行", header_row_idx)

            # 确保 random_code 列存在
            random_code_col = None
            for col_idx, cell in enumerate(ws[header_row_idx], 1):
                if cell.value == "random_code":
                    random_code_col = col_idx
                    break

            if random_code_col is None:
                random_code_col = ws.max_column + 1
                ws.cell(row=header_row_idx, column=random_code_col, value="random_code")

            col_map = {cell.value: col_idx for col_idx, cell in enumerate(ws[header_row_idx], 1) if cell.value}

            # Feature 2: 检查是否已有输出列
            has_output_cols = self._check_output_columns_present(col_map)

            extracted_list = []
            skipped_count = 0
            already_evaluated_count = 0

            start_row = header_row_idx + 1
            for row_idx in range(start_row, ws.max_row + 1):
                # 跳过完全空行
                is_empty_row = True
                for col_idx in range(1, ws.max_column + 1):
                    if col_idx == random_code_col:
                        continue
                    cell_val = ws.cell(row=row_idx, column=col_idx).value
                    if cell_val is not None and str(cell_val).strip() != "":
                        is_empty_row = False
                        break
                if is_empty_row:
                    continue

                # 生成/获取 random_code
                code_cell = ws.cell(row=row_idx, column=random_code_col)
                if code_cell.value is None:
                    code_cell.value = f"RPA_{uuid.uuid4().hex[:8]}"
                new_code = str(code_cell.value)

                # Feature 2: 如果已有输出列，检查该行是否4列全空
                if has_output_cols:
                    all_empty = True
                    for col_name in self.OUTPUT_COLUMNS:
                        val = ws.cell(row=row_idx, column=col_map[col_name]).value
                        if val and str(val).strip() != "":
                            all_empty = False
                            break
                    if not all_empty:
                        already_evaluated_count += 1
                        continue  # 已有结果，跳过

                # Feature 1: 检查需求描述是否为空
                requirement_desc = self._find_field_value(
                    ws, row_idx, col_map, self.target_fields_map["requirement_desc"], default=""
                )

                if not requirement_desc:
                    # Feature 1: 空需求描述 → 4列全写"需求描述不清晰"
                    for i, col_name in enumerate(self.OUTPUT_COLUMNS):
                        out_col = col_map.get(col_name)
                        if not out_col:
                            out_col = ws.max_column + 1 + i
                            ws.cell(row=header_row_idx, column=out_col, value=col_name)
                            col_map[col_name] = out_col
                        ws.cell(row=row_idx, column=col_map[col_name], value="需求描述不清晰")
                    skipped_count += 1
                    continue  # 不加入 AI 提交列表

                # 提取其他字段
                item = {"random_code": new_code, "requirement_desc": requirement_desc}
                for field, keywords in self.target_fields_map.items():
                    if field == "requirement_desc":
                        continue
                    item[field] = self._find_field_value(ws, row_idx, col_map, keywords)

                extracted_list.append(item)

            wb.save(excel_file_path)
            logger.info("✅ [Excel] 成功提取 %s 行有效数据，跳过空描述 %s 行，已有评估结果 %s 行。",
                         len(extracted_list), skipped_count, already_evaluated_count)
            return (extracted_list, skipped_count, already_evaluated_count)
        finally:
            wb.close()

    @staticmethod
    def _extract_json_from_string(s: str) -> dict:
        try:
            return json.loads(s.strip())
        except Exception:
            pass
        match = re.search(r'```json\s*(\{[\s\S]*?\})\s*```', s) or re.search(r'(\{[\s\S]*\})', s)
        if match:
            try:
                return json.loads(match.group(1))
            except Exception:
                pass
        return None


    def write_requirements_to_excel(self, file_path: str, requirements_list: list):

        logger.info("✍️ [Excel] 开始将 AI 结果写回文件: %s", file_path)
        req_data = []

        for item in requirements_list:
            try:
                d = self._extract_json_from_string(item["requirement_json"])
                if not d:
                    continue

                courses = d.get("推荐课程", [])
                course_text = ""
                if courses:
                    course_list = []
                    for idx, c in enumerate(courses):
                        name = c.get('课程名称', '未知课程')
                        reason = c.get('推荐理由', '')
                        link = c.get('课程链接', '无链接')
                        course_list.append(f"{idx+1}. {name}\n   理由: {reason}\n   链接: {link}")
                    course_text = "\n\n".join(course_list)
                else:
                    course_text = "暂无推荐课程"

                feasibility_raw = d.get("可行性判断", "")
                if isinstance(feasibility_raw, dict):
                    feasibility_value = feasibility_raw.get("技术可行性", "")
                else:
                    feasibility_value = str(feasibility_raw).strip()

                formatted = [
                    feasibility_value,
                    f"{d.get('优先级建议',{}).get('等级','')}。{d.get('优先级建议',{}).get('理由','')}",
                    "\n".join(f"{i+1}. {q}" for i, q in enumerate(d.get("待确认问题", []))),
                    course_text
                ]
                req_data.append({"random_code": item["random_code"], "formatted": formatted})
            except Exception as e:
                logger.warning("⚠️ [Excel] 解析某条数据时发生异常，已跳过: %s", e)
                continue

        wb = openpyxl.load_workbook(file_path)
        try:
            ws = wb.active

            header_row_idx = 1
            random_code_col = None

            for r in range(1, min(ws.max_row + 1, 20)):
                for c_idx, cell in enumerate(ws[r], 1):
                    if cell.value == "random_code":
                        header_row_idx = r
                        random_code_col = c_idx
                        break
                if random_code_col:
                    break

            if not random_code_col:
                logger.error("❌ [Excel] 找不到 random_code 列，无法回填数据！")
                return

            code_to_row = {str(ws.cell(row=r, column=random_code_col).value): r
                           for r in range(header_row_idx + 1, ws.max_row + 1)}

            new_headers = self.OUTPUT_COLUMNS
            header_col_map = {c.value: i for i, c in enumerate(ws[header_row_idx], 1) if c.value in new_headers}

            current_max_col = ws.max_column
            for h in new_headers:
                if h not in header_col_map:
                    current_max_col += 1
                    header_col_map[h] = current_max_col
                    ws.cell(row=header_row_idx, column=current_max_col, value=h)

            for req in req_data:
                row = code_to_row.get(req["random_code"])
                if not row:
                    continue
                for i, header in enumerate(new_headers):
                    ws.cell(row=row, column=header_col_map[header], value=req["formatted"][i])

            wb.save(file_path)
            logger.info("✅ [Excel] AI 结果精准写入完毕！")
        finally:
            wb.close()

    def check_remaining_empty(self, file_path: str) -> list:

        logger.info("🔍 [Excel] 正在二次校验 Excel 空行: %s", file_path)
        wb = openpyxl.load_workbook(file_path)
        try:
            ws = wb.active

            header_row_idx = self._find_header_row(ws)
            col_map = {cell.value: col_idx for col_idx, cell in enumerate(ws[header_row_idx], 1) if cell.value}

            random_code_col = col_map.get("random_code")
            if not random_code_col:
                logger.warning("⚠️ [Excel] 找不到 random_code 列，跳过二次校验")
                return []

            # 检查输出列是否存在
            for col_name in self.OUTPUT_COLUMNS:
                if col_name not in col_map:
                    logger.warning("⚠️ [Excel] 找不到 %s 列，跳过二次校验", col_name)
                    return []

            empty_rows = []
            start_row = header_row_idx + 1
            for row_idx in range(start_row, ws.max_row + 1):
                # 跳过完全空行
                is_empty_row = True
                for ci in range(1, ws.max_column + 1):
                    if ci == random_code_col:
                        continue
                    if ws.cell(row=row_idx, column=ci).value is not None:
                        is_empty_row = False
                        break
                if is_empty_row:
                    continue

                # 检查4列是否全空
                all_empty = True
                for col_name in self.OUTPUT_COLUMNS:
                    val = ws.cell(row=row_idx, column=col_map[col_name]).value
                    if val and str(val).strip() != "":
                        all_empty = False
                        break

                if all_empty:
                    rc = str(ws.cell(row=row_idx, column=random_code_col).value or "")
                    if not rc:
                        continue

                    item = {"random_code": rc}
                    for field, keywords in self.target_fields_map.items():
                        found_value = "暂不清楚"
                        for kw in keywords:
                            if kw in col_map:
                                val = ws.cell(row=row_idx, column=col_map[kw]).value
                                if val and str(val).strip():
                                    found_value = str(val).strip()
                                    break
                        item[field] = found_value
                    empty_rows.append(item)

            logger.info("🔍 [Excel] 二次校验发现 %s 行仍未评估", len(empty_rows))
            return empty_rows
        finally:
            wb.close()

    def finalize_excel(self, file_path: str):

        logger.info("🎨 [Excel] 开始美化文件: %s", file_path)
        wb = openpyxl.load_workbook(file_path)
        try:
            ws = wb.active

            # 定位 random_code 列并删除
            random_code_col = None
            header_row_idx = 1
            for r in range(1, min(ws.max_row + 1, 20)):
                for c_idx, cell in enumerate(ws[r], 1):
                    if cell.value == "random_code":
                        header_row_idx = r
                        random_code_col = c_idx
                        break
                if random_code_col:
                    break

            if random_code_col:
                ws.delete_cols(random_code_col)
                logger.info("🧹 [Excel] 已清理内部辅助列: random_code")

            # 表头样式
            ws.row_dimensions[header_row_idx].height = 33
            header_font = Font(name='Microsoft YaHei', size=11, bold=True, color="FFFFFF")
            header_fill = PatternFill(start_color="70AD47", end_color="70AD47", fill_type="solid")
            header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

            for col_idx in range(1, ws.max_column + 1):
                header_cell = ws.cell(row=header_row_idx, column=col_idx)
                header_cell.font = header_font
                header_cell.fill = header_fill
                header_cell.alignment = header_alignment

                h_val = header_cell.value
                col_letter = get_column_letter(col_idx)
                if h_val == "可行性判断":
                    ws.column_dimensions[col_letter].width = 30
                elif h_val in ["优先级建议", "待确认问题", "推荐课程"]:
                    ws.column_dimensions[col_letter].width = 55

            # 数据行样式
            for row_idx in range(header_row_idx + 1, ws.max_row + 1):
                ws.row_dimensions[row_idx].height = 73
                for col_idx in range(1, ws.max_column + 1):
                    data_cell = ws.cell(row=row_idx, column=col_idx)
                    data_cell.alignment = Alignment(wrap_text=True, vertical='top')

            wb.save(file_path)
            logger.info("✅ [Excel] 美化和清理完成！")
        finally:
            wb.close()

    def read_all_rows_for_report(self, file_path: str) -> list:
        logger.info("📊 [Excel] 正在读取全部行数据用于报告: %s", file_path)
        wb = openpyxl.load_workbook(file_path)
        try:
            ws = wb.active

            header_row_idx = self._find_header_row(ws)
            col_map = {cell.value: col_idx for col_idx, cell in enumerate(ws[header_row_idx], 1) if cell.value}

            # 智能嗅探额外字段
            extra_cols = {}  # {field_name: col_idx}
            for field, keywords in self.report_extra_fields.items():
                for kw in keywords:
                    if kw in col_map:
                        extra_cols[field] = col_map[kw]
                        break
                    else:
                        for cname, cidx in col_map.items():
                            if kw in str(cname):
                                extra_cols[field] = cidx
                                break
                    if field in extra_cols:
                        break
                # 找不到就不包含

            # 映射 target_fields_map
            field_col_map = {}
            for field, keywords in self.target_fields_map.items():
                for kw in keywords:
                    if kw in col_map:
                        field_col_map[field] = col_map[kw]
                        break
                    else:
                        for cname, cidx in col_map.items():
                            if kw in str(cname):
                                field_col_map[field] = cidx
                                break
                    if field in field_col_map:
                        break

            # 额外字段友好名
            extra_display_names = {
                "proposer": "提出人",
                "ability_module": "能力模块",
            }
            field_display_names = {
                "requirement_desc": "场景描述",
                "industry": "部门",
                "systems": "涉及系统",
                "data_volume": "操作频率",
            }

            # 检查输出列
            output_col_map = {}
            for col_name in self.OUTPUT_COLUMNS:
                if col_name in col_map:
                    output_col_map[col_name] = col_map[col_name]

            random_code_col = col_map.get("random_code")
            all_rows = []
            start_row = header_row_idx + 1
            for row_idx in range(start_row, ws.max_row + 1):
                # 跳过完全空行
                is_empty_row = True
                for ci in range(1, ws.max_column + 1):
                    if ci == random_code_col:
                        continue
                    if ws.cell(row=row_idx, column=ci).value is not None:
                        is_empty_row = False
                        break
                if is_empty_row:
                    continue

                row_data = {}

                # 提取核心字段
                for field, col_idx in field_col_map.items():
                    val = ws.cell(row=row_idx, column=col_idx).value
                    display_name = field_display_names.get(field, field)
                    row_data[display_name] = str(val).strip() if val else ""

                # 提取额外字段
                for field, col_idx in extra_cols.items():
                    val = ws.cell(row=row_idx, column=col_idx).value
                    display_name = extra_display_names.get(field, field)
                    row_data[display_name] = str(val).strip() if val else ""

                # 提取输出列
                for col_name, col_idx in output_col_map.items():
                    val = ws.cell(row=row_idx, column=col_idx).value
                    row_data[col_name] = str(val).strip() if val else ""

                # 跳过连场景描述都没有的行
                if not row_data.get("场景描述", ""):
                    continue

                all_rows.append(row_data)

            logger.info("📊 [Excel] 报告数据读取完毕: %s 行", len(all_rows))
            return all_rows
        finally:
            wb.close()