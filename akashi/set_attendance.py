#!/usr/bin/env python3
"""
AKASHI (https://atnd.ak4.jp) 一括打刻スクリプト

指定した月の平日（月〜金）すべてに 9:00 出勤 / 18:00 退勤 の打刻を登録する。

APIトークンと企業IDはスクリプトに書かず、別途指定する:
  - 環境変数 AKASHI_API_TOKEN / AKASHI_COMPANY_ID
  - もしくは .env 形式の設定ファイル (--env-file, 既定: スクリプトと同じ場所の .env)
  - もしくは --token-file (トークンだけを書いたファイル)

使い方:
  # 確認のみ（既定はドライラン。APIは呼ばない）
  python3 set_attendance.py 2026-12

  # 実際に打刻を登録
  python3 set_attendance.py 2026-12 --execute

  # 祝日や休暇日を除外
  python3 set_attendance.py 2026-12 --exclude 2026-12-29,2026-12-30,2026-12-31 --execute
"""
from __future__ import annotations

import argparse
import calendar
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API_BASE = os.environ.get("AKASHI_API_BASE", "https://atnd.ak4.jp/api/cooperation")

# AKASHI 公開API の打刻種別
STAMP_CLOCK_IN = 11   # 出勤
STAMP_CLOCK_OUT = 12  # 退勤


def load_env_file(path: Path) -> None:
    """KEY=VALUE 形式のファイルを読み、未設定の環境変数だけを埋める。"""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def parse_month(s: str) -> tuple[int, int]:
    try:
        d = dt.datetime.strptime(s, "%Y-%m")
    except ValueError:
        raise argparse.ArgumentTypeError("月は YYYY-MM 形式で指定してください (例: 2026-12)")
    return d.year, d.month


def parse_time(s: str) -> dt.time:
    try:
        return dt.datetime.strptime(s, "%H:%M").time()
    except ValueError:
        raise argparse.ArgumentTypeError("時刻は HH:MM 形式で指定してください (例: 09:00)")


def parse_dates(s: str) -> set[dt.date]:
    try:
        return {dt.date.fromisoformat(p.strip()) for p in s.split(",") if p.strip()}
    except ValueError:
        raise argparse.ArgumentTypeError("日付は YYYY-MM-DD をカンマ区切りで指定してください")


def weekdays_of_month(year: int, month: int) -> list[dt.date]:
    _, last = calendar.monthrange(year, month)
    days = (dt.date(year, month, d) for d in range(1, last + 1))
    return [d for d in days if d.weekday() < 5]  # 0=月 ... 4=金


def japanese_holidays(days: list[dt.date]) -> set[dt.date]:
    """jpholiday がインストールされていれば祝日を返す。"""
    try:
        import jpholiday  # type: ignore
    except ImportError:
        print("警告: jpholiday が未インストールのため祝日判定をスキップします "
              "(pip install jpholiday)", file=sys.stderr)
        return set()
    return {d for d in days if jpholiday.is_holiday(d)}


def post_stamp(company_id: str, token: str, stamp_type: int, when: dt.datetime) -> dict:
    url = f"{API_BASE}/{urllib.parse.quote(company_id)}/stamps"
    body = json.dumps({
        "token": token,
        "type": stamp_type,
        "stampedAt": when.strftime("%Y/%m/%d %H:%M:%S"),
        "timezone": "+09:00",
    }).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            data = json.loads(res.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"HTTP {e.code}: {detail}") from None
    if data.get("success") is False:
        raise RuntimeError(f"APIエラー: {json.dumps(data.get('errors', data), ensure_ascii=False)}")
    return data


def main() -> int:
    p = argparse.ArgumentParser(description="AKASHI: 指定月の平日に出退勤打刻を一括登録")
    p.add_argument("month", type=parse_month, help="対象月 (YYYY-MM)")
    p.add_argument("--start", type=parse_time, default=parse_time("09:00"), help="出勤時刻 (既定 09:00)")
    p.add_argument("--end", type=parse_time, default=parse_time("18:00"), help="退勤時刻 (既定 18:00)")
    p.add_argument("--exclude", type=parse_dates, default=set(),
                   help="除外する日付 (カンマ区切り YYYY-MM-DD)")
    p.add_argument("--skip-holidays", action="store_true",
                   help="日本の祝日を除外 (jpholiday が必要)")
    p.add_argument("--env-file", type=Path, default=Path(__file__).with_name(".env"),
                   help="APIトークン等を記載した設定ファイル (既定: スクリプトと同じ場所の .env)")
    p.add_argument("--token-file", type=Path, help="APIトークンのみを記載したファイル")
    p.add_argument("--company-id", help="企業ID (ログイン時の企業ID)。未指定時は AKASHI_COMPANY_ID")
    p.add_argument("--interval", type=float, default=1.0, help="API呼び出し間隔(秒) 既定 1.0")
    p.add_argument("--execute", action="store_true", help="実際にAPIへ送信する (未指定時はドライラン)")
    args = p.parse_args()

    load_env_file(args.env_file)

    token = os.environ.get("AKASHI_API_TOKEN", "")
    if args.token_file:
        token = args.token_file.read_text(encoding="utf-8").strip()
    company_id = args.company_id or os.environ.get("AKASHI_COMPANY_ID", "")

    if args.start >= args.end:
        p.error("--start は --end より前の時刻にしてください")

    year, month = args.month
    days = weekdays_of_month(year, month)
    excluded = set(args.exclude)
    if args.skip_holidays:
        excluded |= japanese_holidays(days)
    targets = [d for d in days if d not in excluded]

    print(f"対象: {year}年{month}月 平日 {len(targets)} 日 "
          f"({args.start:%H:%M}-{args.end:%H:%M})"
          + (f" / 除外 {len(days) - len(targets)} 日" if len(days) != len(targets) else ""))

    if not args.execute:
        for d in targets:
            print(f"  [DRY-RUN] {d} ({'月火水木金'[d.weekday()]}) "
                  f"出勤 {args.start:%H:%M} / 退勤 {args.end:%H:%M}")
        print("\nドライランです。登録するには --execute を付けて再実行してください。")
        return 0

    # 公開API仕様 6.6: stampedAt は「クライアントでの打刻日時」であり、
    # 実際の打刻は打刻サーバ側の時刻になる。過去/未来日の一括登録はできないため送信を禁止する。
    p.error("打刻APIはサーバ時刻で打刻されるため、指定日時での一括登録はできません。"
            "（全件が実行時刻で打刻されてしまうため送信を中止しました）")

    if not token:
        p.error("APIトークンが未指定です (AKASHI_API_TOKEN / --env-file / --token-file)")
    if not company_id:
        p.error("企業IDが未指定です (AKASHI_COMPANY_ID / --company-id)")

    failures = 0
    for d in targets:
        for stamp_type, t, label in ((STAMP_CLOCK_IN, args.start, "出勤"),
                                     (STAMP_CLOCK_OUT, args.end, "退勤")):
            when = dt.datetime.combine(d, t)
            try:
                post_stamp(company_id, token, stamp_type, when)
                print(f"  OK   {when:%Y-%m-%d %H:%M} {label}")
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"  FAIL {when:%Y-%m-%d %H:%M} {label}: {e}", file=sys.stderr)
            time.sleep(args.interval)

    print(f"\n完了: 成功 {len(targets) * 2 - failures} 件 / 失敗 {failures} 件")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
