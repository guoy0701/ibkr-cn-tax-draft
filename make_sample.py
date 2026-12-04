#!/usr/bin/env python3
"""生成合成样例：两份盈透 Flex Query XML（2025、2026）、一份手填 CSV、一份假汇率表。

全部是脚本编出来的：账户号、股票代码（AAA、BBB、8888）、ISIN、价格、汇率都是假的，
只为演示和测试，不对应任何真实账户和真实中间价。

Flex XML 的元素名和属性名按盈透公开的 Flex Query 参考文档写（FlexQueryResponse /
FlexStatements / FlexStatement / Trades / Trade / CashTransactions / CashTransaction）。
以下几点是假设，拿到真实导出后请核对：
  - 日期用默认的 yyyyMMdd，dateTime 用 yyyyMMdd;HHmmss；
  - Trade.proceeds 买入为负、卖出为正，ibCommission 为负；
  - CashTransaction.type 用 "Dividends"、"Withholding Tax"、"Broker Interest Received"；
    预扣税 amount 为负数，冲回为正数；
  - issuerCountryCode 在 Trade 和 CashTransaction 上都有（实际导出里如果没有，
    工具会按交易所/币种推定并提醒）；
  - levelOfDetail：成交明细为 EXECUTION，汇总行为 SYMBOL_SUMMARY；现金流水明细为 DETAIL。
"""
import csv
import datetime as dt
from pathlib import Path
from xml.sax.saxutils import quoteattr

HERE = Path(__file__).resolve().parent
OUT = HERE / "sample"
ACCOUNT = "U0000000"  # 假账户


def attrs(d):
    return " ".join(f"{k}={quoteattr(str(v))}" for k, v in d.items())


def trade(tid, sym, cur, country, exch, date, time, qty, price, comm, cat="STK", lod="EXECUTION"):
    proceeds = -qty * price
    return attrs({
        "accountId": ACCOUNT, "currency": cur, "assetCategory": cat, "symbol": sym,
        "description": f"SAMPLE {sym} CORP", "conid": 100000 + tid, "isin": f"XX00000{tid:05d}",
        "listingExchange": exch, "issuerCountryCode": country,
        "tradeID": tid, "tradeDate": date, "dateTime": f"{date};{time}",
        "quantity": qty, "tradePrice": price, "proceeds": f"{proceeds:.2f}",
        "ibCommission": f"{-comm:.2f}", "ibCommissionCurrency": cur, "taxes": "0",
        "buySell": "BUY" if qty > 0 else "SELL", "openCloseIndicator": "O" if qty > 0 else "C",
        "levelOfDetail": lod,
    })


def cash(tid, typ, sym, cur, country, date, amount, desc):
    return attrs({
        "accountId": ACCOUNT, "currency": cur, "assetCategory": "STK" if sym else "",
        "symbol": sym, "description": desc, "issuerCountryCode": country,
        "dateTime": date, "settleDate": date, "amount": f"{amount:.2f}", "type": typ,
        "transactionID": tid, "levelOfDetail": "DETAIL",
    })


def flex(year, trades, cashes):
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<FlexQueryResponse queryName="SAMPLE_TAX" type="AF">',
             '<FlexStatements count="1">',
             f'<FlexStatement accountId="{ACCOUNT}" fromDate="{year}0101" toDate="{year}1231" '
             f'period="Year" whenGenerated="{year + 1}0105;090000">',
             "<Trades>"]
    lines += [f"<Trade {t} />" for t in trades]
    lines += ["</Trades>", "<CashTransactions>"]
    lines += [f"<CashTransaction {c} />" for c in cashes]
    lines += ["</CashTransactions>", "</FlexStatement>", "</FlexStatements>", "</FlexQueryResponse>", ""]
    return "\n".join(lines)


def fake_rate(cur, d):
    """假汇率：按月缓慢变化，再加一点按日的小波动。不是真实中间价。"""
    m = (d.year - 2025) * 12 + d.month
    if cur == "USD":
        return 7.0000 + 0.0100 * m + 0.0003 * (d.day % 7)
    if cur == "HKD":
        return 0.9000 + 0.0010 * m + 0.00005 * (d.day % 7)
    if cur == "GBP":
        return 9.0000 + 0.0100 * m
    raise ValueError(cur)


def main():
    OUT.mkdir(exist_ok=True)
    y25 = flex(2025, [
        trade(1, "AAA", "USD", "US", "NASDAQ", "20250310", "100000", 100, 10.00, 1.00),
    ], [])
    y26 = flex(2026, [
        trade(2, "AAA", "USD", "US", "NASDAQ", "20260115", "100000", 50, 12.00, 1.00),
        # 汇总行：工具应跳过，否则会重复计数
        trade(2, "AAA", "USD", "US", "NASDAQ", "20260115", "100000", 50, 12.00, 1.00, lod="SYMBOL_SUMMARY"),
        trade(3, "BBB", "USD", "US", "NYSE", "20260210", "100000", 200, 20.00, 1.00),
        trade(4, "AAA", "USD", "US", "NASDAQ", "20260615", "100000", -120, 15.00, 1.50),
        trade(5, "BBB", "USD", "US", "NYSE", "20260910", "100000", -200, 17.00, 1.00),
        trade(6, "8888", "HKD", "HK", "SEHK", "20260320", "100000", 1000, 50.00, 18.00),
        trade(7, "8888", "HKD", "HK", "SEHK", "20261020", "100000", -1000, 55.00, 18.00),
        # 期权：工具只提醒不计算
        trade(8, "AAA 261218C00020000", "USD", "US", "CBOE", "20260401", "100000", 1, 1.00, 0.70, cat="OPT"),
    ], [
        cash(101, "Dividends", "AAA", "USD", "US", "20260320", 30.00,
             "AAA(XX0000000001) CASH DIVIDEND USD 0.30 PER SHARE (Ordinary Dividend)"),
        cash(102, "Withholding Tax", "AAA", "USD", "US", "20260320", -3.00,
             "AAA(XX0000000001) CASH DIVIDEND USD 0.30 PER SHARE - US TAX"),
        cash(103, "Dividends", "AAA", "USD", "US", "20260918", 9.00,
             "AAA(XX0000000001) CASH DIVIDEND USD 0.30 PER SHARE (Ordinary Dividend)"),
        # 假设这一笔时 W-8BEN 过期，被按 30% 扣
        cash(104, "Withholding Tax", "AAA", "USD", "US", "20260918", -2.70,
             "AAA(XX0000000001) CASH DIVIDEND USD 0.30 PER SHARE - US TAX"),
        cash(105, "Broker Interest Received", "", "USD", "", "20260505", 40.00,
             "USD CREDIT INT FOR APR-2026"),
        cash(106, "Deposits/Withdrawals", "", "USD", "", "20260105", 5000.00, "CASH RECEIPTS"),
    ])
    (OUT / "flex_2025_SAMPLE.xml").write_text(y25, encoding="utf-8")
    (OUT / "flex_2026_SAMPLE.xml").write_text(y26, encoding="utf-8")

    with open(OUT / "manual_2026_SAMPLE.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "kind", "country", "currency", "amount", "foreign_tax", "note"])
        w.writerow(["2026-06-30", "利息", "HK", "HKD", "1200.00", "0", "港卡定期利息（样例）"])
        w.writerow(["2026-12-31", "interest", "HK", "HKD", "800.00", "0", "港卡活期利息（样例）"])
        w.writerow(["2026-03-31", "工资", "GB", "GBP", "20000.00", "3000.00", "回国当年英国工资（样例）"])

    with open(OUT / "rates_SAMPLE_假汇率.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "currency", "rate", "unit", "note"])
        d = dt.date(2025, 1, 1)
        while d <= dt.date(2026, 12, 31):
            for cur in ("USD", "HKD", "GBP"):
                unit = 1
                w.writerow([d.isoformat(), cur, f"{fake_rate(cur, d) * unit:.4f}", unit, "SAMPLE 非真实中间价"])
            d += dt.timedelta(days=1)
    print(f"样例已生成：{OUT}")


if __name__ == "__main__":
    main()
