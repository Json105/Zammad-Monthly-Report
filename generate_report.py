from __future__ import annotations

import requests
import pandas as pd
import os
import re
import shutil
import sys
import argparse
import random
import logging
import calendar
from datetime import datetime, timedelta
from dateutil.relativedelta import relativedelta
from concurrent.futures import ThreadPoolExecutor
from dotenv import dotenv_values

from zammad_utils.api import fetch_ticket_articles
from zammad_utils.config import ZammadConfig, load_zammad_config
from zammad_utils.date_utils import (
    calculate_cutoff_range,
    calculate_custom_range,
    calculate_month_range,
    days_in_month,
)
from zammad_utils.report_metrics import (
    ESTIMATED_COMPLETION_COLUMN,
    LS_NOTE_COLUMN,
    build_summary_dataframe,
    classify_valid_service_tickets,
    extract_ls_notes_from_articles,
    format_excel_table_sheet,
    format_pending_time,
)

logger = logging.getLogger(__name__)

# === 預設對照字典 ===
# ⚠️ 以下 ID → 名稱的對應僅適用於特定 Zammad 實例，作為 API 回傳資料前的
#    fallback 基礎。實際執行時會優先使用 API 動態取得的對應值覆蓋。
DEFAULT_STATE_DICT = {
    1: "new", 2: "open", 3: "pending reminder", 4: "closed", 
    5: "merged", 6: "removed", 7: "pending close"
}

DEFAULT_GROUP_DICT = {
    1: "Users / General", 2: "Software", 3: "Hardware", 4: "Network",
    5: "Infrastructure", 6: "Security", 7: "ERP / Core", 8: "Development"
}

DEFAULT_USER_DICT = {
    1: "-", 2: "System Admin"
}


def generate_mock_tickets(
    year_month: str,
    count: int = 65,
    *,
    start_date: str = "",
    end_date: str = "",
):
    """產生高品質的模擬工單資料供 Demo 或測試使用"""
    period_desc = f"{start_date} ~ {end_date}" if (start_date and end_date) else year_month
    print(f"🎲 正在產生 {period_desc} 的模擬工單資料 (共 {count} 筆)...")
    
    statuses = ["closed", "closed", "closed", "closed", "open", "pending reminder", "merged"]
    groups = [
        "Software", "Account & Access", "Hardware", "Email Security",
        "Network", "ERP / Core", "On/Offboarding", "Peripherals & Printing",
        "IT Request & Project", "Others"
    ]
    assignees = ["Alex Chen", "Sarah Lin", "Jason Wu", "Emily Wang", "David Chang"]
    requesters = [
        "Michael Scott", "Jim Halpert", "Pam Beesly", "Dwight Schrute",
        "Stanley Hudson", "Kevin Malone", "Angela Martin", "Group-IT Support"
    ]
    sample_titles = [
        ("SOP - 新進員工帳號與權限開通標準流程建立", "SOP, onboarding"),
        ("VPN 連線異常，無法連入內網系統", "network, vpn"),
        ("公司印表機驅動程式重新設定需求", "hardware, printer"),
        ("SOP - 辦公室網路障礙通報與緊急應變指引", "SOP, incident"),
        ("筆記型電腦黑屏無法開機，需申請備用機", "hardware, urgent"),
        ("ERP 系統權限申請與審核表單流轉異常", "erp, permission"),
        ("Outlook 收到疑似釣魚信件，請協助資安確認", "security, urgent"),
        ("螢幕閃爍問題排查與線材更換", "hardware"),
        ("軟體授權轉移與安裝需求", "software, license"),
        ("Teams / OneDrive 檔案同步異常處理", "software, cloud"),
        ("離職員工資產清點與帳號封鎖", "offboarding, asset"),
        ("SOP - 伺服器定期備份與異地還原操作手冊", "SOP, backup"),
        ("SOP - 資安事件通報與釣魚信件處置指引", "SOP, security"),
        ("遠端桌面連線逾時無法存取資料庫", "network, database"),
        ("新進同仁 NB 配發與基礎環境部署", "hardware, onboarding"),
        ("總部全球 IT 系統定期同步與資安查核", "Group-IT Support, audit"),
    ]

    if start_date and end_date:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        end_dt = datetime.strptime(end_date, "%Y-%m-%d")
        span_days = max((end_dt - start_dt).days, 1)
    else:
        year, month = map(int, year_month.split('-'))
        month_days = days_in_month(year, month)
        start_dt = datetime(year, month, 1)
        end_dt = datetime(year, month, month_days)
        span_days = max((end_dt - start_dt).days, 1)

    mock_tickets = []
    for i in range(1, count + 1):
        ticket_num = f"56{random.randint(5000, 5999)}"
        title, tags = random.choice(sample_titles)
        status = random.choice(statuses)
        group = random.choice(groups)
        requester = random.choice(requesters)

        # 模擬少量歷史跨期/跨月在辦工單 (展示累積未結指標)
        if random.random() < 0.12 and status in ["open", "pending reminder"]:
            c_dt = start_dt - timedelta(days=random.randint(3, 28))
            u_dt = start_dt + timedelta(days=random.randint(0, min(10, span_days)))
            create_date = c_dt.strftime("%Y-%m-%d")
            update_date = u_dt.strftime("%Y-%m-%d")
        else:
            c_dt = start_dt + timedelta(days=random.randint(0, span_days))
            u_dt = min(c_dt + timedelta(days=random.randint(0, 5)), end_dt)
            create_date = c_dt.strftime("%Y-%m-%d")
            update_date = u_dt.strftime("%Y-%m-%d")

        mock_ls_samples = [
            "下次現場支援一併檢測設備",
            "待供應商報價確認後安排更換",
            "已通知使用者備份資料並排程處理",
        ]
        est_completion = (
            (u_dt + timedelta(days=random.randint(3, 14))).strftime("%Y-%m-%d")
            if status in ("pending reminder", "pending close")
            else ""
        )
        mock_tickets.append({
            '工單編號': ticket_num,
            '主旨': f"{title} (#{i})" if random.random() > 0.5 else title,
            '標籤': tags if random.random() > 0.3 else "",
            '狀態': status,
            '群組': group,
            '處理人': random.choice(assignees),
            '提單人': requester,
            '建立時間': create_date,
            '最後更新時間': update_date,
            ESTIMATED_COMPLETION_COLUMN: est_completion,
            LS_NOTE_COLUMN: random.choice(mock_ls_samples) if random.random() < 0.15 else "",
        })

    return mock_tickets


def filter_stale_closed_tickets(df: pd.DataFrame, start_date: str) -> pd.DataFrame:
    """
    過濾在查詢月份前就已建立、且在查詢月份前就已結案/合併且無任何當月活動的歷史工單。
    """
    if df.empty or not {'建立時間', '最後更新時間', '狀態'}.issubset(df.columns):
        return df

    is_stale_closed = (
        (df['建立時間'] < start_date) &
        (df['最後更新時間'] < start_date) &
        (df['狀態'].isin(['closed', 'merged', 'removed']))
    )
    dropped_count = is_stale_closed.sum()
    if dropped_count > 0:
        print(f"🧹 已自動過濾 {dropped_count} 筆查詢月份前已結案且無當月活動的歷史舊工單")
        df = df[~is_stale_closed]
    return df


def fetch_zammad_tickets(url: str, token: str, start_date: str, end_date: str, report_end: str):
    """透過 Zammad API 撈取真實工單 (包含當月新進工單 + 跨月結案與歷史在辦未結工單，自動加總)"""
    headers = {"Authorization": f"Token token={token}"}
    
    state_dict = DEFAULT_STATE_DICT.copy()
    try:
        states_res = requests.get(f"{url}/api/v1/ticket_states", headers=headers, timeout=10)
        if states_res.status_code == 200:
            for s in states_res.json():
                state_dict[s['id']] = s['name']
    except requests.exceptions.RequestException as e:
        logger.warning("取得 ticket_states 失敗，使用預設值: %s", e)

    group_dict = DEFAULT_GROUP_DICT.copy()
    user_dict = DEFAULT_USER_DICT.copy()
    user_email_dict = {}

    print(f"📡 連線至 Zammad: {url}")
    print(f"📅 報表統計區間: {start_date} ~ {end_date}")
    print(f"📅 報告視角截止日: {report_end}")

    # 1. 查詢當月新進工單
    query_new = f"created_at:>={start_date} AND created_at:<={end_date}"
    # 2. 查詢跨月結案/異動工單 (過去開立、當月更新/結案)
    query_updated = f"created_at:<{start_date} AND updated_at:>={start_date} AND updated_at:<={end_date}"
    # 3. 查詢歷史在辦未結工單 (過去開立、目前仍處於 open / pending reminder / new 狀態；pending close 視為結案)
    query_pending = f"created_at:<{start_date} AND (state_id:1 OR state_id:2 OR state_id:3)"

    queries_to_run = [
        ("📥 當月新進工單", query_new),
        ("🔄 跨月結案/異動工單", query_updated),
        ("⏳ 歷史在辦未結工單", query_pending),
    ]

    all_tickets_map = {}

    for label, q in queries_to_run:
        page = 1
        sub_count = 0
        while True:
            try:
                response = requests.get(
                    f"{url}/api/v1/tickets/search",
                    headers=headers,
                    params={"query": q, "per_page": 100, "page": page},
                    timeout=30
                )
            except requests.exceptions.RequestException as e:
                print(f"❌ 連線失敗 ({label}): {e}")
                break

            if response.status_code != 200:
                print(f"⚠️ API 查詢略過 (狀態碼 {response.status_code}): {response.text}")
                break
                
            data = response.json()
            if not data or 'assets' not in data or 'Ticket' not in data['assets']:
                break
                
            tickets_on_page = list(data['assets']['Ticket'].values())
            for t in tickets_on_page:
                t_id = t.get('id')
                if t_id and t_id not in all_tickets_map:
                    all_tickets_map[t_id] = t
                    sub_count += 1
            
            # 動態更新 assets 對照字典
            if 'State' in data['assets']:
                for state_id, state_info in data['assets']['State'].items():
                    state_dict[int(state_id)] = state_info['name']
                    
            if 'Group' in data['assets']:
                for group_id, group_info in data['assets']['Group'].items():
                    group_dict[int(group_id)] = group_info['name']
                    
            if 'User' in data['assets']:
                for user_id, user_info in data['assets']['User'].items():
                    fullname = f"{user_info.get('firstname', '')} {user_info.get('lastname', '')}".strip()
                    user_dict[int(user_id)] = fullname or user_info.get('login', f"User {user_id}")
                    user_email_dict[int(user_id)] = (user_info.get('email') or '').strip().lower()
            
            if len(tickets_on_page) < 100:
                break
                
            page += 1
        print(f"  ➜ {label}: 成功擷取 {sub_count} 筆")

    all_tickets = list(all_tickets_map.values())

    if not all_tickets:
        return []

    # 擷取 Tags (使用 ThreadPoolExecutor 併發加速)
    print(f"🏷️  撈取到 {len(all_tickets)} 筆工單，正在同步 Tags 標籤資訊...")
    def fetch_tag(ticket):
        ticket_id = ticket.get('id')
        if not ticket_id:
            ticket['tags'] = ""
            return
        try:
            tag_res = requests.get(
                f"{url}/api/v1/tags", 
                headers=headers, 
                params={"object": "Ticket", "o_id": ticket_id},
                timeout=10
            )
            if tag_res.status_code == 200:
                ticket['tags'] = ", ".join(tag_res.json().get('tags', []))
            else:
                ticket['tags'] = ""
        except requests.exceptions.RequestException as e:
            logger.warning("取得工單 #%s tags 失敗: %s", ticket_id, e)
            ticket['tags'] = ""

    with ThreadPoolExecutor(max_workers=10) as executor:
        list(executor.map(fetch_tag, all_tickets))

    # 資料轉換為 DataFrame
    df = pd.DataFrame(all_tickets)
    if 'state_id' in df.columns:
        raw_state_series = df['state_id'].map(state_dict).fillna(df['state_id']).astype(str)
        if 'pending_time' in df.columns:
            df[ESTIMATED_COMPLETION_COLUMN] = [
                format_pending_time(pt, raw_st)
                for pt, raw_st in zip(df['pending_time'], raw_state_series)
            ]
        else:
            df[ESTIMATED_COMPLETION_COLUMN] = ""
        # 狀態標準化：pending close 歸類為 closed, pending reminder 歸類為 open
        df['狀態'] = raw_state_series.replace({
            'pending close': 'closed',
            'pending reminder': 'open'
        })
    else:
        df[ESTIMATED_COMPLETION_COLUMN] = ""
    if 'group_id' in df.columns:
        df['群組'] = df['group_id'].map(group_dict).fillna(df['group_id'])
    if 'owner_id' in df.columns:
        df['處理人'] = df['owner_id'].map(user_dict).fillna(df['owner_id'])
    if 'customer_id' in df.columns:
        df['提單人'] = df['customer_id'].map(user_dict).fillna(df['customer_id'])
        df['提單人Email'] = df['customer_id'].map(user_email_dict).fillna('')
        
    df = df.rename(columns={
        'number': '工單編號',
        'title': '主旨',
        'tags': '標籤',
        'created_at': '建立時間',
        'updated_at': '最後更新時間'
    })

    if '建立時間' in df.columns:
        df['建立時間'] = pd.to_datetime(df['建立時間']).dt.strftime('%Y-%m-%d')
    if '最後更新時間' in df.columns:
        df['最後更新時間'] = pd.to_datetime(df['最後更新時間']).dt.strftime('%Y-%m-%d')

    # 提單人組織網域篩選：從 config 的 allowed_domains 讀取
    config = load_zammad_config(require=False)
    allowed_domains = config.allowed_domains if config else ()

    if '提單人Email' in df.columns and allowed_domains:
        is_allowed = df['提單人Email'].str.lower().str.endswith(allowed_domains)
        dropped_count = (~is_allowed).sum()
        if dropped_count > 0:
            print(f"🧹 已自動過濾 {dropped_count} 筆非授權網域提單的無效工單")
            df = df[is_allowed]

    # 歷史已結舊工單過濾
    df = filter_stale_closed_tickets(df, start_date)

    # 擷取過濾後有效範圍工單內的 "LS:" 備註訊息（避免對無效/陳舊工單發送多餘 API 請求）
    if not df.empty and 'id' in df.columns:
        unique_tids = [int(tid) for tid in df['id'].dropna().unique()]
        print(f"📝 正在從 {len(unique_tids)} 筆工單文章擷取 LS: 備註...")
        api_cfg = ZammadConfig(url=url.rstrip("/"), token=token)

        def fetch_ls_note(tid: int) -> tuple[int, str]:
            articles = fetch_ticket_articles(api_cfg, tid)
            return tid, extract_ls_notes_from_articles(articles)

        ls_notes_map: dict[int, str] = {}
        with ThreadPoolExecutor(max_workers=10) as executor:
            for tid, ls_text in executor.map(fetch_ls_note, unique_tids):
                ls_notes_map[tid] = ls_text

        df[LS_NOTE_COLUMN] = df['id'].map(ls_notes_map).fillna("")
    else:
        df[LS_NOTE_COLUMN] = ""

    columns_to_export = [
        '工單編號',
        '主旨',
        '標籤',
        '狀態',
        '群組',
        '處理人',
        '提單人',
        '建立時間',
        '最後更新時間',
        ESTIMATED_COMPLETION_COLUMN,
        LS_NOTE_COLUMN,
    ]
    final_columns = [col for col in columns_to_export if col in df.columns]
    return df[final_columns].to_dict(orient='records')


def _resolve_hq_email() -> str:
    """Resolve HQ email marker from environment, root .env, or zammad-report-slide/.env."""
    env_hq = os.getenv("HQ_EMAIL", "").strip()
    if env_hq:
        return env_hq
    if os.path.exists(".env"):
        root_hq = (dotenv_values(".env").get("HQ_EMAIL") or "").strip()
        if root_hq:
            return root_hq
    slide_env_path = os.path.join("zammad-report-slide", ".env")
    if os.path.exists(slide_env_path):
        return (dotenv_values(slide_env_path).get("VITE_HQ_EMAIL") or "").strip()
    return ""


def export_reports(
    ticket_records: list,
    year_month: str,
    output_slide_data: bool = True,
    *,
    start_date: str = "",
    end_date: str = "",
):
    """匯出 Excel 報表 (含有效服務工單驗證 Table) 與 Open-Slide 用的 tickets.json"""
    if not ticket_records:
        print("⚠️ 查無任何工單資料，略過匯出。")
        return

    df = pd.DataFrame(ticket_records)
    if ESTIMATED_COMPLETION_COLUMN not in df.columns:
        df[ESTIMATED_COMPLETION_COLUMN] = ""
    if LS_NOTE_COLUMN not in df.columns:
        df[LS_NOTE_COLUMN] = ""

    # 1. 匯出 Excel (含有效服務工單驗證 Table、統計驗證摘要、全部工單與狀態分頁)
    hq_email = _resolve_hq_email()
    valid_df, all_df, summary = classify_valid_service_tickets(
        ticket_records,
        year_month,
        hq_email=hq_email,
        start_date=start_date,
        end_date=end_date,
    )
    summary_df = build_summary_dataframe(summary)

    excel_filename = f"Zammad_Report_{year_month}.xlsx"
    used_table_names: set[str] = {"ValidServiceTickets", "AuditSummary", "AllTickets"}

    with pd.ExcelWriter(excel_filename, engine='openpyxl') as writer:
        # 有效服務工單（排除 merged，供核對簡報統計來源）
        valid_df.to_excel(writer, sheet_name='有效服務工單', index=False)
        format_excel_table_sheet(writer.sheets['有效服務工單'], valid_df, 'ValidServiceTickets')

        # 統計驗證摘要（對應簡報各項數字指標）
        summary_df.to_excel(writer, sheet_name='統計驗證摘要', index=False)
        format_excel_table_sheet(writer.sheets['統計驗證摘要'], summary_df, 'AuditSummary')

        # 全部工單（保留原始擷取與排除標記）
        all_df.to_excel(writer, sheet_name='全部工單', index=False)
        format_excel_table_sheet(writer.sheets['全部工單'], all_df, 'AllTickets')

        # 依狀態自動拆分工作表
        if '狀態' in df.columns:
            for idx, state in enumerate(df['狀態'].unique(), start=1):
                df_state = df[df['狀態'] == state].reset_index(drop=True)
                safe_sheet_name = str(state)[:30].replace('/', '_').replace('\\', '_')
                df_state.to_excel(writer, sheet_name=safe_sheet_name, index=False)

                base_table_name = f"Status_{re.sub(r'[^A-Za-z0-9_]', '_', safe_sheet_name)}"
                table_name = base_table_name
                while table_name in used_table_names:
                    table_name = f"{base_table_name}_{idx}"
                used_table_names.add(table_name)
                format_excel_table_sheet(writer.sheets[safe_sheet_name], df_state, table_name)

    print(
        f"📊 Excel 報表產出成功: {excel_filename} "
        f"(有效服務工單 {summary['total_valid']} 筆 / 全部 {summary['total_raw']} 筆)"
    )

    # 2. 匯出 Open Slide 專用的 JSON、同步 .xlsx 供單一頁面內直接下載，並產生專屬簡報
    if output_slide_data:
        json_dir = os.path.join("zammad-report-slide", "public", "data")
        os.makedirs(json_dir, exist_ok=True)
        json_filename = os.path.join(json_dir, "tickets.json")
        df.to_json(json_filename, orient='records', force_ascii=False, indent=2)
        # 同步備份特定月份的 JSON 與 Excel 封裝檔
        archive_json = os.path.join(json_dir, f"tickets_{year_month}.json")
        df.to_json(archive_json, orient='records', force_ascii=False, indent=2)
        slide_excel_path = os.path.join(json_dir, excel_filename)
        shutil.copy2(excel_filename, slide_excel_path)
        print(f"✅ 簡報資料與 Excel 附件已同步至: {json_dir}/")

        # 自動在 Open Slide 中生成該期專屬簡報 (如 slides/report-YYYY-MM/index.tsx 或區間目錄)
        slide_folder = os.path.join("zammad-report-slide", "slides", f"report-{year_month}")
        os.makedirs(slide_folder, exist_ok=True)
        slide_index = os.path.join(slide_folder, "index.tsx")
        is_period_mode = bool(start_date and end_date)
        slide_title = (
            f"IT Support {start_date} ~ {end_date} 週期報表"
            if is_period_mode
            else f"IT Support {year_month} 月報"
        )
        period_options = (
            f",\n  startDate: '{start_date}',\n  endDate: '{end_date}',\n  periodLabel: '{start_date.replace('-', '/')} – {end_date.replace('-', '/')}'"
            if is_period_mode
            else ""
        )
        slide_content = f"""import type {{ SlideMeta }} from '@open-slide/core';
import ticketsData from '../../public/data/tickets_{year_month}.json';
import excelReportUrl from '../../public/data/{excel_filename}?url';
import {{ createReportSlides, design, transition }} from '../../themes/monthlyReportTemplate';

export const meta: SlideMeta = {{
  title: '{slide_title}',
  theme: 'isometric',
}};

export {{ design, transition }};
export default createReportSlides(ticketsData, {{
  excelReportUrl,
  excelFilename: '{excel_filename}'{period_options},
}});
"""
        with open(slide_index, "w", encoding="utf-8") as f:
            f.write(slide_content)
        print(f"🎯 Open Slide 簡報已自動生成: {slide_folder}/ (可於瀏覽器左側選單點選 report-{year_month})")


def main():
    logging.basicConfig(
        level=logging.WARNING,
        format="%(levelname)s [%(name)s] %(message)s",
    )

    parser = argparse.ArgumentParser(
        description="Zammad Report Generator - 自動從 Zammad 產出服務週期/月度 Excel 報表與簡報資料",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""範例使用:
  python generate_report.py                                    # 預設以每月 15 日為基準抓取最新完整週期 (如 10/15 - 11/15)
  python generate_report.py --month 2026-11                    # 抓取結束於 2026-11-15 的 15 日週期 (2026-10-15 ~ 2026-11-15)
  python generate_report.py --month 2026-10 --full-month       # 抓取完整自然月 (2026-10-01 ~ 2026-10-31)
  python generate_report.py --start 2026-10-15 --end 2026-11-15 # 自訂起迄日期區間
  python generate_report.py --mock                             # 快速產生模擬資料供 Demo 體驗
        """
    )
    parser.add_argument("--month", type=str, help="指定報表結束月份 (格式: YYYY-MM)")
    parser.add_argument("--start", type=str, help="自訂起始日期 (格式: YYYY-MM-DD，需搭配 --end)")
    parser.add_argument("--end", type=str, help="自訂結束日期 (格式: YYYY-MM-DD，需搭配 --start)")
    parser.add_argument("--cutoff-day", type=int, default=15, help="每月結算基準日 (預設: 15，代表前月 15 日至當月 15 日)")
    parser.add_argument("--full-month", action="store_true", help="改用完整自然月 (1 號至月底) 而非結算日週期")
    parser.add_argument("--mock", action="store_true", help="使用模擬資料產生報表 (無需連線 Zammad)")
    parser.add_argument("--mock-count", type=int, default=60, help="模擬資料筆數 (預設: 60)")

    args = parser.parse_args()

    # 計算查詢區間 (使用共用模組)
    use_period_dates = False
    try:
        if args.start or args.end:
            if not (args.start and args.end):
                print("❌ 使用自訂區間時必須同時指定 --start 與 --end (格式: YYYY-MM-DD)")
                sys.exit(1)
            month_range = calculate_custom_range(args.start, args.end)
            use_period_dates = True
        elif args.full_month:
            month_range = calculate_month_range(args.month)
        else:
            month_range = calculate_cutoff_range(args.month, cutoff_day=args.cutoff_day)
            use_period_dates = True
    except ValueError as e:
        print(f"❌ 日期或月份格式錯誤: {e}")
        sys.exit(1)

    year_month = month_range.year_month
    start_date = month_range.start_date
    end_date = month_range.end_date
    report_end = month_range.report_end

    # 執行 Mock 模式或 API 連線模式
    if args.mock:
        records = generate_mock_tickets(
            year_month,
            count=args.mock_count,
            start_date=start_date if use_period_dates else "",
            end_date=end_date if use_period_dates else "",
        )
        export_reports(
            records,
            year_month,
            start_date=start_date if use_period_dates else "",
            end_date=end_date if use_period_dates else "",
        )
        print("\n🎉 模擬資料產生完成！你可以直接執行以下指令啟動簡報：")
        print("   cd zammad-report-slide && npm run dev\n")
    else:
        config = load_zammad_config(require=True)
        # load_zammad_config calls sys.exit(1) if config is invalid,
        # so we are guaranteed a valid config here.

        records = fetch_zammad_tickets(config.url, config.token, start_date, end_date, report_end)
        export_reports(
            records,
            year_month,
            start_date=start_date if use_period_dates else "",
            end_date=end_date if use_period_dates else "",
        )
        print("\n🎉 報表處理完成！")


if __name__ == "__main__":
    main()