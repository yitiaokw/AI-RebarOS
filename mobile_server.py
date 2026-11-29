这份代码在原文件基础上仅做了 2 处安全脱敏，核心业务逻辑保持完全不变
```python
from fastapi import FastAPI, UploadFile, File, Request, Form
from fastapi.responses import HTMLResponse, StreamingResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
import io
import os
import base64
import requests
import re
from PIL import Image, ImageOps
import openpyxl
import datetime
import urllib.parse
from collections import defaultdict
import traceback

app = FastAPI()

# 全局门禁暗号（部署时通过环境变量配置）
SECRET_PASS = os.environ.get("SECRET_PASS", "demo_pass")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# 百度智能云 OCR 密钥（部署时通过环境变量配置）
API_KEY = os.environ.get("BAIDU_API_KEY", "YOUR_BAIDU_API_KEY")
SECRET_KEY = os.environ.get("BAIDU_SECRET_KEY", "YOUR_BAIDU_SECRET_KEY")


def get_access_token():
    url = f"https://aip.baidubce.com/oauth/2.0/token?grant_type=client_credentials&client_id={API_KEY}&client_secret={SECRET_KEY}"
    resp = requests.post(url, timeout=5)
    return resp.json().get("access_token")


@app.get("/")
async def read_html():
    with open("mobile_ui.html", "r", encoding="utf-8") as f:
        html_content = f.read()
    return HTMLResponse(content=html_content)


@app.get("/logo3.png")
async def get_logo():
    if os.path.exists("logo3.png"):
        return FileResponse("logo3.png")
    return HTMLResponse(status_code=404)


@app.post("/api/process_image")
async def process_image(request: Request):
    try:
        form = await request.form()
        password = form.get("password", "")
        mode = form.get("mode", "manual")
        split_x_str = form.get("split_x", "")

        if password != SECRET_PASS:
            return {"status": "error", "msg": "暗号错误，拒绝访问！"}

        file = form.get("file")
        if not file:
            return {"status": "error", "msg": "没有接收到图片文件"}

        contents = await file.read()
        img = Image.open(io.BytesIO(contents))
        img = ImageOps.exif_transpose(img)

        if img.width > 2000 or img.height > 2000:
            img.thumbnail((2000, 2000))

        pad = 30
        padded_img = Image.new('RGB', (img.width + pad * 2, img.height + pad * 2), (255, 255, 255))
        padded_img.paste(img, (pad, pad))

        buffer = io.BytesIO()
        padded_img.save(buffer, format="JPEG", quality=95)
        img_b64 = base64.b64encode(buffer.getvalue()).decode("utf-8")

        token = get_access_token()
        ocr_url = f"https://aip.baidubce.com/rest/2.0/ocr/v1/accurate?access_token={token}"
        payload = "image=" + requests.utils.quote(img_b64) + "&detect_direction=true"
        headers = {'Content-Type': 'application/x-www-form-urlencoded'}

        resp = requests.post(ocr_url, headers=headers, data=payload, timeout=30)
        res_json = resp.json()

        if "error_code" in res_json:
            return {"status": "error", "msg": f"百度OCR报错: {res_json.get('error_msg')}"}

        direction = res_json.get("direction", 0)
        img_w = padded_img.width
        img_h = padded_img.height

        words_result = res_json.get("words_result", [])
        raw_data = []

        for item in words_result:
            txt = item.get("words", "")
            loc = item.get("location", {})
            if not txt or not loc:
                continue

            orig_left, orig_top = float(loc["left"]), float(loc["top"])
            orig_w, orig_h = float(loc["width"]), float(loc["height"])
            orig_x = orig_left + orig_w / 2.0
            orig_y = orig_top + orig_h / 2.0

            if direction == 1:
                x_center, y_center, w, h = img_h - orig_y, orig_x, orig_h, orig_w
            elif direction == 2:
                x_center, y_center, w, h = img_w - orig_x, img_h - orig_y, orig_w, orig_h
            elif direction == 3:
                x_center, y_center, w, h = orig_y, img_w - orig_x, orig_h, orig_w
            else:
                x_center, y_center, w, h = orig_x, orig_y, orig_w, orig_h

            x_min, x_max = x_center - w / 2.0, x_center + w / 2.0
            raw_data.append({
                "txt": txt,
                "y": y_center,
                "x_min": x_min,
                "x_max": x_max,
                "x_center": x_center,
                "h": h
            })

        if not raw_data:
            return {"status": "success", "data": []}

        customer_guess = "散客"
        bottom_items = sorted(raw_data, key=lambda x: x["y"])[-12:]
        for item in reversed(bottom_items):
            txt_nospace = item["txt"].replace(" ", "")
            if (
                not re.search(r'[\d=＝xX*×Φ\.]', txt_nospace)
                and len(txt_nospace) >= 2
                and "年" not in txt_nospace
                and "月" not in txt_nospace
            ):
                customer_guess = item["txt"]
                break

        raw_data.sort(key=lambda b: b["x_center"])
        columns = []

        if mode == "manual" and split_x_str:
            ratios = [float(x) for x in split_x_str.split(",")]
            ratios.sort()
            upright_w = img_h if direction in [1, 3] else img_w
            split_lines_px = [r * upright_w for r in ratios]

            buckets = [[] for _ in range(len(split_lines_px) + 1)]
            for b in raw_data:
                placed = False
                for idx, line_x in enumerate(split_lines_px):
                    if b["x_center"] < line_x:
                        buckets[idx].append(b)
                        placed = True
                        break
                if not placed:
                    buckets[-1].append(b)
            columns = [bucket for bucket in buckets if bucket]

        elif mode == "single":
            columns = [raw_data]

        else:
            current_col = []
            upright_w = img_h if direction in [1, 3] else img_w
            gap_threshold = upright_w * 0.08
            for b in raw_data:
                if not current_col:
                    current_col.append(b)
                else:
                    avg_x = sum(c["x_center"] for c in current_col) / len(current_col)
                    if b["x_center"] - avg_x > gap_threshold:
                        columns.append(current_col)
                        current_col = [b]
                    else:
                        current_col.append(b)
            if current_col:
                columns.append(current_col)

        final_cleaned_data = []

        for i, col_blocks in enumerate(columns):
            current_spec = "未知"
            final_cleaned_data.append({"type": "divider", "val": f" ------ 第 {i+1} 列单据数据 ------"})

            col_blocks.sort(key=lambda b: b["y"])
            total_h = sum(b["h"] for b in col_blocks)
            avg_h = total_h / len(col_blocks) if col_blocks else 40

            y_tolerance = max(10, avg_h * 0.35)
            lines = []
            for b in col_blocks:
                y = b["y"]
                placed = False
                for line in lines:
                    if abs(line['y'] - y) < y_tolerance:
                        line['elements'].append(b)
                        placed = True
                        break
                if not placed:
                    lines.append({'y': y, 'elements': [b]})

            for line in lines:
                line['elements'].sort(key=lambda e: e["x_min"])

                has_eq_in_line = any('=' in el["txt"] or '＝' in el["txt"] for el in line['elements'])
                eq_idx = -1
                if has_eq_in_line:
                    for idx, el in enumerate(line['elements']):
                        if '=' in el["txt"] or '＝' in el["txt"]:
                            eq_idx = idx
                            break

                for idx, e in enumerate(line['elements']):
                    txt_clean = e["txt"].replace(" ", "")
                    if not txt_clean:
                        continue

                    # 1. 强特征：带 Φ、中、Ф 等符号时直接更新当前规格
                    m_strong = re.search(r'(?<!\d)(6|8|10|12|14|16|18|20|22|25|28|32)[中pPqQ∮\$ΦФ]', txt_clean)
                    if m_strong:
                        current_spec = m_strong.group(1) + "Φ"
                        e["txt"] = e["txt"].replace(m_strong.group(0), "")
                        continue

                    # 2. 弱特征：加入形似字符纠错并在安全位置判定
                    txt_norm = txt_clean.upper().replace('B', '8').replace('S', '8').replace('Z', '2')
                    is_safe_position = (not has_eq_in_line and idx <= 1) or (has_eq_in_line and idx < eq_idx)

                    if is_safe_position:
                        m_weak = re.fullmatch(r'(6|8|10|12|14|16|18|20|22|25|28|32)(0|[^0-9M米N=＝X\*×])*', txt_norm)
                        if m_weak:
                            current_spec = m_weak.group(1) + "Φ"
                            e["txt"] = ""
                            continue

                # 数据提取逻辑（向下继承最新的 current_spec）
                valid_texts = [e["txt"].strip() for e in line['elements'] if e["txt"].strip()]
                if not valid_texts:
                    continue
                line_str = " ".join(valid_texts)

                line_str = re.sub(r'([\d\.]+)\s*[m米nN]\s*[-~_—,，:：]*\s*(\d{1,4})$', r'\1m=\2', line_str)
                line_str = re.sub(r'([=＝]\s*\d+)[cCUu\(\)°]+', r'\g<1>0', line_str)
                line_str = re.sub(r'(\d)\s*[-~_—,，:：]\s*(\d{1,2}[m米]?[=＝])', r'\1.\2', line_str)

                if '=' in line_str or '＝' in line_str:
                    parts = re.split(r'[=＝]', line_str)
                    if len(parts) < 2:
                        continue
                    left_part = parts[0]
                    right_part = parts[1].strip()

                    right_part = re.sub(r'^[lI|/\\]+', '1', right_part)
                    right_part = re.sub(r'^[oO]+', '0', right_part)
                    right_part = re.sub(r'^[sS]+', '5', right_part)
                    right_part = re.sub(r'^[^0-9]+', '', right_part)

                    count_match = re.search(r'^(\d+)', right_part)
                    if not count_match:
                        continue
                    count_val = int(count_match.group(1))

                    if count_val > 500:
                        count_val = int(str(count_val)[:2])

                    left_part = re.sub(r'[m米nN]', '', left_part).strip()
                    display_expr = "-"
                    length_val = ""

                    left_part_nospace = left_part.replace(" ", "")
                    if re.search(r'[xX*×]', left_part_nospace):
                        display_expr = re.sub(r'[xX×]', '*', left_part_nospace)
                        dims = display_expr.split('*')
                        if len(dims) >= 2:
                            try:
                                w = float(re.sub(r'[^\d\.]', '', dims[0]))
                                h = float(re.sub(r'[^\d\.]', '', dims[1]))
                                length_val = f"{((w + h) * 2 / 100 + 0.1):.2f}"
                            except Exception:
                                pass
                    else:
                        try:
                            left_part_nospace = left_part_nospace.replace('B', '8').replace('Z', '2').replace('z', '2')
                            nums = re.findall(r'\d+(?:\.\d+)?', left_part_nospace)
                            if nums:
                                num_str = nums[-1]
                                num = float(num_str)

                                if '.' not in num_str:
                                    if len(num_str) >= 3:
                                        num = num / 100
                                    elif len(num_str) == 2:
                                        num = num / 10

                                length_val = f"{num:.2f}" if num != int(num) else str(int(num))
                        except Exception:
                            pass

                    if length_val and count_val > 0:
                        final_cleaned_data.append({
                            "spec": current_spec,
                            "expr": display_expr,
                            "length": length_val,
                            "count": count_val
                        })

        return {"status": "success", "data": final_cleaned_data, "customer_name": customer_guess}

    except Exception as e:
        return {"status": "error", "msg": f"服务器内部错误: {str(e)}"}


@app.post("/api/export_excel")
async def export_excel(request: Request):
    try:
        payload = await request.json()
        table_data = payload.get("data", [])
        customer_name = payload.get("customer_name", "散客")
        unit_price = float(payload.get("unit_price", 3.6))

        base_dir = os.path.dirname(os.path.abspath(__file__))
        template_path = os.path.join(base_dir, "货单模版.xlsx")

        if not os.path.exists(template_path):
            return {"status": "error", "msg": "找不到 货单模版.xlsx，请确认已上传"}

        wb = openpyxl.load_workbook(template_path)
        ws = wb.active

        current_time = datetime.datetime.now()
        ws['C4'] = customer_name
        ws['H4'] = f"日期： {current_time.strftime('%Y年%m月%d日')}"

        def safe_write(r, c, val):
            try:
                cell = ws.cell(row=r, column=c)
                if type(cell).__name__ != 'MergedCell':
                    cell.value = val
            except Exception:
                pass

        summary = {}
        for item in table_data:
            spec = str(item.get("spec", "")).replace("Φ", "")
            length = float(item.get("length") or 0)
            count = int(item.get("count") or 0)
            weight_val = float(item.get("weight") or 0)

            if spec not in summary:
                summary[spec] = {"len": 0, "weight_val": weight_val}
            summary[spec]["len"] += length * count
            summary[spec]["weight_val"] = weight_val

        row_idx = 7
        sorted_specs = sorted(summary.keys(), key=lambda x: int(x) if x.isdigit() else 999, reverse=True)

        for i, spec in enumerate(sorted_specs):
            if row_idx >= 15:
                break

            tot_len = summary[spec]["len"]
            w_val = summary[spec]["weight_val"]

            safe_write(row_idx, 2, f"{spec}Φ")
            safe_write(row_idx, 3, f"{tot_len:.2f}m*{w_val}")

            if i == 0:
                safe_write(row_idx, 4, "kg")

            safe_write(row_idx, 5, f"=ROUND({tot_len}*{w_val}, 0)")
            row_idx += 1

        summary_row = 9
        amt_ref = f"INT(SUM(E7:E15)*F{summary_row})"
        safe_write(summary_row, 6, unit_price)

        safe_write(summary_row, 7, f'=IF({amt_ref}>=100000, MOD(INT({amt_ref}/100000), 10), "")')
        safe_write(summary_row, 8, f'=IF({amt_ref}>=10000, MOD(INT({amt_ref}/10000), 10), "")')
        safe_write(summary_row, 9, f'=IF({amt_ref}>=1000, MOD(INT({amt_ref}/1000), 10), "")')
        safe_write(summary_row, 10, f'=IF({amt_ref}>=100, MOD(INT({amt_ref}/100), 10), "")')
        safe_write(summary_row, 11, f'=IF({amt_ref}>=10, MOD(INT({amt_ref}/10), 10), "")')
        safe_write(summary_row, 12, f'=IF({amt_ref}>=0, MOD({amt_ref}, 10), "")')
        safe_write(summary_row, 13, 0)
        safe_write(summary_row, 14, 0)

        ws['B16'] = f'="合计金额：" & TEXT({amt_ref}, "[DBNum2]") & "元"'
        ws['H16'] = f'={amt_ref} & "元"'

        buffer = io.BytesIO()
        wb.save(buffer)
        buffer.seek(0)

        return StreamingResponse(
            buffer,
            headers={
                'Content-Disposition': "attachment; filename=export.xlsx",
                'Access-Control-Expose-Headers': 'Content-Disposition'
            },
            media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
    except Exception as e:
        return {"status": "error", "msg": str(e)}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
