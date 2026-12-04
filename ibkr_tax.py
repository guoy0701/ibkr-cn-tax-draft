#!/usr/bin/env python3
"""ibkr-cn-tax-draft：把盈透（IBKR）Flex Query 账单和手填的港卡利息、海外工资，
测算成中国居民个人“境外所得”年度申报的草稿数。

辅助测算，不是税务意见，申报前请自行核对或咨询专业人士。

只用 Python 3.8+ 标准库，离线运行，不联网、不上传。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, List, Optional, Tuple

__version__ = "0.1.0"

D = Decimal
ZERO = D(0)
TAX_RATE = D("0.20")  # 利息股息红利所得、财产转让所得的比例税率（个人所得税法第三条）
CARRY_YEARS = 5       # 超限额部分结转年数（财政部 税务总局公告2020年第3号 第六条）

DISCLAIMER = "辅助测算，不是税务意见，申报前请自行核对或咨询专业人士"

FX_MODES = {
    "year-end": "全年统一按纳税年度最后一日（12-31）的人民币汇率中间价折算",
    "prev-month-end": "每笔按取得所得当月的上一月最后一日的人民币汇率中间价折算（买入成本按买入当月取）",
    "txn-date": "每笔按发生当日的人民币汇率中间价折算（买入成本按买入当日取）",
}
OFFSET_MODES = {
    "country": "同一国家（地区）内全年股票买卖盈亏相抵后，净收益为正才计税",
    "none": "每笔卖出单独算，亏损的按 0 计，不和盈利相抵（偏保守）",
}

# 交易所 → 国家（地区）。只在 Flex 里没有 issuerCountryCode、也没有 --country-map 时兜底用。
EXCHANGE_COUNTRY = {
    "NYSE": "US", "NASDAQ": "US", "ARCA": "US", "AMEX": "US", "BATS": "US", "IEX": "US",
    "NYSEARCA": "US", "PINK": "US", "ISLAND": "US", "SMART": None,
    "SEHK": "HK", "SEHKNTL": "HK", "SEHKSZSE": "HK",
    "LSE": "GB", "LSEETF": "GB", "TSE": "JP", "SGX": "SG", "ASX": "AU",
    "TSX": "CA", "IBIS": "DE", "FWB": "DE", "SBF": "FR", "AEB": "NL",
}
CURRENCY_COUNTRY = {"USD": "US", "HKD": "HK", "GBP": "GB", "JPY": "JP", "SGD": "SG",
                    "AUD": "AU", "CAD": "CA"}

COUNTRY_NAME = {"US": "美国", "HK": "中国香港", "GB": "英国", "JP": "日本", "SG": "新加坡",
                "AU": "澳大利亚", "CA": "加拿大", "DE": "德国", "FR": "法国", "NL": "荷兰",
                "IE": "爱尔兰", "KY": "开曼群岛", "MO": "中国澳门", "TW": "中国台湾", "CN": "中国内地"}

# 盈透 CashTransaction.type 的取值（按盈透 Flex 文档里的 Cash Transactions 类型名，大小写不敏感）
DIVIDEND_TYPES = {"dividends", "payment in lieu of dividends"}
INTEREST_TYPES = {"broker interest received", "bond interest received", "credit interest"}
WHT_TYPES = {"withholding tax"}
IGNORED_CASH_TYPES = {"broker interest paid", "other fees", "deposits/withdrawals",
                      "deposits & withdrawals", "commission adjustments", "bond interest paid",
                      "broker fees", "price adjustments"}

# 默认的协定限制税率：股息（只对股息的境外预扣税生效）。
# 中美税收协定第十条：股息征税不超过股息总额的 10%。超出部分属于“按协定不应征收”的税，
# 不能在国内抵免（公告2020年第3号 第四条），应向美国申请退还。用 --treaty-cap US=none 关掉。
DEFAULT_TREATY_CAPS = {"US": D("0.10")}


class InputError(Exception):
    """输入数据有问题，需要用户修正。"""


def q2(x: Decimal) -> Decimal:
    return x.quantize(D("0.01"), ROUND_HALF_UP)


def dec(s, default=ZERO) -> Decimal:
    if s is None:
        return default
    s = str(s).strip().replace(",", "")
    if s == "" or s == "--":
        return default
    try:
        return D(s)
    except InvalidOperation:
        raise InputError(f"不是数字：{s!r}")


def parse_date(s: str) -> dt.date:
    """盈透 Flex 的日期格式可在查询设置里改，这里认常见几种：
    20250314 / 2025-03-14 / 20250314;101500 / 2025-03-14, 10:15:00 / 03/14/2025 / 2025/3/14"""
    if s is None:
        raise InputError("缺日期")
    s = s.strip()
    m = re.match(r"^(\d{4})(\d{2})(\d{2})", s)
    if m:
        return dt.date(int(m[1]), int(m[2]), int(m[3]))
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m:
        return dt.date(int(m[1]), int(m[2]), int(m[3]))
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        return dt.date(int(m[3]), int(m[1]), int(m[2]))
    raise InputError(f"认不出的日期：{s!r}")


def sort_key_dt(s: Optional[str]) -> str:
    return re.sub(r"\D", "", s or "")


def cname(code: str) -> str:
    return f"{COUNTRY_NAME.get(code, code)}({code})"


# ---------------------------------------------------------------- 数据结构
@dataclass
class Trade:
    when: str            # 排序用的时间串
    date: dt.date
    symbol: str
    currency: str
    country: str
    qty: Decimal         # 买入为正、卖出为负
    money: Decimal       # 成交金额绝对值（不含佣金）
    fee: Decimal         # 佣金和交易费用的绝对值
    src: str


@dataclass
class CashItem:
    date: dt.date
    kind: str            # interest / dividend / salary / tax
    country: str
    currency: str
    amount: Decimal      # 收入为正；tax 行为“已缴税额”，正数=缴了税，负数=退回
    symbol: str = ""
    tax_for: str = ""    # 仅 tax 行：dividend / interest / salary
    desc: str = ""
    src: str = ""


@dataclass
class Lot:
    date: dt.date
    qty: Decimal
    cost: Decimal        # 原币总成本，含买入佣金
    src: str = ""


@dataclass
class Sale:
    date: dt.date
    symbol: str
    country: str
    currency: str
    qty: Decimal
    proceeds: Decimal    # 原币
    fee: Decimal         # 原币
    cost: Decimal        # 原币（含买入佣金）
    income_cny: Decimal = ZERO
    cost_cny: Decimal = ZERO
    fee_cny: Decimal = ZERO
    lots: List[Tuple[dt.date, Decimal, Decimal]] = field(default_factory=list)

    @property
    def gain_cny(self) -> Decimal:
        return self.income_cny - self.cost_cny - self.fee_cny


class Warnings(list):
    def add(self, msg: str):
        if msg not in self:
            self.append(msg)


# ---------------------------------------------------------------- 汇率
class Rates:
    """汇率表 CSV：date,currency,rate[,unit]
    rate = unit 个外币折多少人民币（中间价公告里日元等按 100 单位报，就填 unit=100）。
    本工具不联网取汇率，请自己从中国外汇交易中心公布的人民币汇率中间价抄录。"""

    def __init__(self, rows: List[Tuple[dt.date, str, Decimal]]):
        self.by_cur: Dict[str, List[Tuple[dt.date, Decimal]]] = defaultdict(list)
        for d, c, r in rows:
            self.by_cur[c.upper()].append((d, r))
        for c in self.by_cur:
            self.by_cur[c].sort()

    @classmethod
    def load(cls, path: Path) -> "Rates":
        rows = []
        with open(path, encoding="utf-8-sig", newline="") as f:
            for i, r in enumerate(csv.DictReader(f), start=2):
                if not (r.get("date") or "").strip():
                    continue
                unit = dec(r.get("unit"), D(1)) or D(1)
                rate = dec(r.get("rate"))
                if rate <= 0:
                    raise InputError(f"{path.name} 第 {i} 行汇率不是正数")
                rows.append((parse_date(r["date"]), r["currency"].strip(), rate / unit))
        return cls(rows)

    def get(self, currency: str, on: dt.date, warn: Optional[Warnings] = None) -> Tuple[Decimal, dt.date]:
        cur = currency.upper()
        if cur == "CNY":
            return D(1), on
        lst = self.by_cur.get(cur)
        if not lst:
            raise InputError(f"汇率表里没有 {cur}，请补上 {on.isoformat()} 及以前最近一个中间价")
        best = None
        for d, r in lst:
            if d <= on:
                best = (r, d)
            else:
                break
        if best is None:
            raise InputError(f"汇率表里没有 {cur} 在 {on.isoformat()} 当天或之前的中间价")
        if warn is not None and (on - best[1]).days > 7:
            warn.add(f"{cur} 在 {on.isoformat()} 没有中间价，借用了 {best[1].isoformat()} 的（相隔 {(on - best[1]).days} 天），请核对")
        return best


def fx_date(mode: str, event: dt.date, year: int) -> dt.date:
    if mode == "year-end":
        return dt.date(year, 12, 31)
    if mode == "prev-month-end":
        return event.replace(day=1) - dt.timedelta(days=1)
    if mode == "txn-date":
        return event
    raise ValueError(mode)


# ---------------------------------------------------------------- 读输入
def load_country_map(path: Optional[Path]) -> Dict[str, str]:
    m: Dict[str, str] = {}
    if not path:
        return m
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if (r.get("symbol") or "").strip():
                m[r["symbol"].strip().upper()] = r["country"].strip().upper()
    return m


def resolve_country(a: dict, symbol: str, currency: str, cmap: Dict[str, str],
                    warn: Warnings) -> str:
    sym = (symbol or "").upper()
    if sym and sym in cmap:
        return cmap[sym]
    code = (a.get("issuerCountryCode") or "").strip().upper()
    fallback = (EXCHANGE_COUNTRY.get((a.get("listingExchange") or "").upper())
                or CURRENCY_COUNTRY.get(currency.upper()))
    if code == "CN":
        warn.add(f"{sym} 的发行人在中国内地（issuerCountryCode=CN），这类 H 股、红筹股的股息和转让"
                 f"算不算境外所得、算哪个国家（地区）待核；本工具暂按上市地 {fallback or '未知'} 归类，"
                 f"可用 --country-map 改")
        code = ""
    if code:
        return code
    if fallback:
        warn.add(f"{sym or currency} 的 Flex 里没有 issuerCountryCode，按上市交易所/币种推定为 {fallback}，"
                 f"请核对（可用 --country-map 指定）")
        return fallback
    raise InputError(f"{sym or currency} 判断不出所得来源国家（地区），请在 --country-map 里补上")


def parse_flex(path: Path, cmap: Dict[str, str], interest_country: str,
               warn: Warnings) -> Tuple[List[Trade], List[CashItem]]:
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as e:
        raise InputError(f"{path.name} 不是合法的 XML：{e}")
    trades: List[Trade] = []
    cash: List[CashItem] = []
    skipped_cat: Dict[str, int] = defaultdict(int)
    stmts = list(root.iter("FlexStatement")) or [root]
    for st in stmts:
        for t in st.iter("Trade"):
            a = t.attrib
            lod = (a.get("levelOfDetail") or "EXECUTION").upper()
            if lod != "EXECUTION":
                continue  # ORDER / SYMBOL_SUMMARY 等汇总行会重复计数
            cat = (a.get("assetCategory") or "STK").upper()
            if cat != "STK":
                skipped_cat[cat] += 1
                continue
            qty = dec(a.get("quantity"))
            if qty == 0:
                continue
            bs = (a.get("buySell") or "").upper()
            if bs.startswith("SELL") and qty > 0:
                qty = -qty
            cur = (a.get("currency") or "").upper()
            comm_cur = (a.get("ibCommissionCurrency") or cur).upper()
            if comm_cur != cur:
                warn.add(f"{a.get('symbol')} 有佣金币种（{comm_cur}）和成交币种（{cur}）不同的成交，"
                         f"本工具按成交币种处理，请核对")
            sym = (a.get("symbol") or "").strip()
            when = a.get("dateTime") or a.get("tradeDate") or ""
            trades.append(Trade(
                when=sort_key_dt(when), date=parse_date(a.get("tradeDate") or when),
                symbol=sym, currency=cur,
                country=resolve_country(a, sym, cur, cmap, warn),
                qty=qty, money=abs(dec(a.get("proceeds"))) or abs(qty * dec(a.get("tradePrice"))),
                fee=abs(dec(a.get("ibCommission"))) + abs(dec(a.get("taxes"))),
                src=f"{path.name}:{a.get('tradeID') or a.get('transactionID') or ''}"))
        for c in st.iter("CashTransaction"):
            a = c.attrib
            if (a.get("levelOfDetail") or "DETAIL").upper() != "DETAIL":
                continue
            typ = (a.get("type") or "").strip().lower()
            amt = dec(a.get("amount"))
            cur = (a.get("currency") or "").upper()
            sym = (a.get("symbol") or "").strip()
            desc = a.get("description") or ""
            d = parse_date(a.get("dateTime") or a.get("settleDate") or a.get("reportDate"))
            src = f"{path.name}:{a.get('transactionID') or ''}"
            if typ in DIVIDEND_TYPES:
                cash.append(CashItem(d, "dividend", resolve_country(a, sym, cur, cmap, warn),
                                     cur, amt, sym, desc=desc, src=src))
                if typ.startswith("payment in lieu"):
                    warn.add(f"{sym} 有“代付股息”（Payment In Lieu Of Dividends，股票被借出时发生），"
                             f"本工具按股息计入，境外有没有按股息扣税请对照账单核对")
            elif typ in INTEREST_TYPES:
                country = (resolve_country(a, sym, cur, cmap, warn) if sym else interest_country)
                cash.append(CashItem(d, "interest", country, cur, amt, sym, desc=desc, src=src))
            elif typ in WHT_TYPES:
                tax_for = "interest" if (not sym or "INTEREST" in desc.upper()) else "dividend"
                country = (resolve_country(a, sym, cur, cmap, warn) if sym else interest_country)
                # 盈透里预扣税是负数（扣走），冲回是正数；这里统一成“已缴税额”正数
                cash.append(CashItem(d, "tax", country, cur, -amt, sym, tax_for=tax_for,
                                     desc=desc, src=src))
            elif typ in IGNORED_CASH_TYPES:
                continue
            else:
                warn.add(f"没处理的现金流水类型：{a.get('type')}（{path.name}），请人工确认要不要计入")
    for cat, n in sorted(skipped_cat.items()):
        warn.add(f"跳过了 {n} 笔 {cat} 类成交（本工具只算股票/ETF；期权、期货、外汇兑换等请另算）")
    return trades, cash


MANUAL_KINDS = {"interest": "interest", "利息": "interest", "dividend": "dividend", "股息": "dividend",
                "salary": "salary", "工资": "salary", "工资薪金": "salary"}


def parse_manual(path: Path) -> List[CashItem]:
    """手填 CSV：date,kind,country,currency,amount,foreign_tax,note
    kind = interest/利息、dividend/股息、salary/工资；country 用两位代码（HK、US、GB…）。"""
    out: List[CashItem] = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for i, r in enumerate(csv.DictReader(f), start=2):
            if not (r.get("date") or "").strip():
                continue
            kind = MANUAL_KINDS.get((r.get("kind") or "").strip().lower())
            if not kind:
                raise InputError(f"{path.name} 第 {i} 行 kind 只能填 interest/dividend/salary（或 利息/股息/工资）")
            country = (r.get("country") or "").strip().upper()
            if not country:
                raise InputError(f"{path.name} 第 {i} 行缺 country")
            d = parse_date(r["date"])
            cur = (r.get("currency") or "").strip().upper()
            note = r.get("note") or ""
            out.append(CashItem(d, kind, country, cur, dec(r.get("amount")), desc=note,
                                src=f"{path.name}:{i}"))
            tax = dec(r.get("foreign_tax"))
            if tax:
                out.append(CashItem(d, "tax", country, cur, tax, tax_for=kind, desc=note,
                                    src=f"{path.name}:{i}"))
    return out


def parse_opening_lots(path: Path) -> List[Tuple[str, str, str, Lot]]:
    """期初持仓 CSV：symbol,currency,country,date,qty,cost（cost=原币总成本，含买入佣金）"""
    out = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for i, r in enumerate(csv.DictReader(f), start=2):
            if not (r.get("symbol") or "").strip():
                continue
            out.append((r["symbol"].strip(), r["currency"].strip().upper(),
                        (r.get("country") or "").strip().upper(),
                        Lot(parse_date(r["date"]), dec(r["qty"]), dec(r["cost"]),
                            f"{path.name}:{i}")))
    return out


def parse_carry(path: Optional[Path]) -> Dict[str, List[List]]:
    """以前年度没抵完的境外税额 CSV：country,year,amount（人民币）"""
    out: Dict[str, List[List]] = defaultdict(list)
    if not path:
        return out
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if (r.get("country") or "").strip():
                out[r["country"].strip().upper()].append([int(r["year"]), dec(r["amount"])])
    return out


def parse_treaty_caps(items: List[str]) -> Dict[str, Optional[Decimal]]:
    caps: Dict[str, Optional[Decimal]] = dict(DEFAULT_TREATY_CAPS)
    for it in items or []:
        if "=" not in it:
            raise InputError(f"--treaty-cap 写法是 国家=税率，如 US=0.10 或 US=none：{it}")
        k, v = it.split("=", 1)
        caps[k.strip().upper()] = None if v.strip().lower() in ("none", "") else dec(v)
    return caps


# ---------------------------------------------------------------- 先进先出
def run_fifo(trades: List[Trade], year: int, opening=None, warn: Optional[Warnings] = None) -> List[Sale]:
    """按 (代码, 币种) 先进先出配对，返回 year 年度内的卖出明细（原币）。
    year 之前的成交只用来建立持仓；year 之后的成交忽略。"""
    warn = warn if warn is not None else Warnings()
    book: Dict[Tuple[str, str], List[Lot]] = defaultdict(list)
    for sym, cur, _country, lot in opening or []:
        book[(sym.upper(), cur)].append(lot)
    for k in book:
        book[k].sort(key=lambda l: l.date)
    sales: List[Sale] = []
    for t in sorted(trades, key=lambda t: (t.date, t.when)):
        if t.date.year > year:
            continue
        key = (t.symbol.upper(), t.currency)
        if t.qty > 0:
            book[key].append(Lot(t.date, t.qty, t.money + t.fee, t.src))
            continue
        need = -t.qty
        held = sum((l.qty for l in book[key]), ZERO)
        if held < need:
            raise InputError(
                f"{t.date} 卖出 {t.symbol} {need} 股，但账上只有 {held} 股可配对。可能是更早年份买的，"
                f"请再加上那一年的 Flex XML（可传多个 --xml），或用 --opening-lots 补期初持仓；"
                f"卖空本工具不支持")
        s = Sale(t.date, t.symbol, t.country, t.currency, need, t.money, t.fee, ZERO)
        while need > 0:
            lot = book[key][0]
            take = min(need, lot.qty)
            part_cost = lot.cost if take == lot.qty else lot.cost * take / lot.qty
            s.lots.append((lot.date, take, part_cost))
            s.cost += part_cost
            lot.qty -= take
            lot.cost -= part_cost
            need -= take
            if lot.qty == 0:
                book[key].pop(0)
        if t.date.year == year:
            sales.append(s)
    return sales


def price_sales(sales: List[Sale], rates: Rates, fx_mode: str, year: int, warn: Warnings) -> None:
    for s in sales:
        if fx_mode == "year-end":
            r, _ = rates.get(s.currency, fx_date(fx_mode, s.date, year), warn)
            s.income_cny, s.fee_cny, s.cost_cny = s.proceeds * r, s.fee * r, s.cost * r
        else:
            r, _ = rates.get(s.currency, fx_date(fx_mode, s.date, year), warn)
            s.income_cny, s.fee_cny = s.proceeds * r, s.fee * r
            s.cost_cny = sum((c * rates.get(s.currency, fx_date(fx_mode, d, year), warn)[0]
                              for d, _q, c in s.lots), ZERO)


# ---------------------------------------------------------------- 汇总与抵免
@dataclass
class CountryResult:
    country: str
    interest_cny: Decimal = ZERO
    dividend_cny: Decimal = ZERO
    salary_cny: Decimal = ZERO
    tr_income: Decimal = ZERO
    tr_cost: Decimal = ZERO
    tr_fee: Decimal = ZERO
    tr_taxable: Decimal = ZERO
    tax_div_paid: Decimal = ZERO       # 股息对应的境外税（折人民币）
    tax_int_paid: Decimal = ZERO
    tax_salary_paid: Decimal = ZERO
    tax_treaty_excess: Decimal = ZERO  # 超协定税率、不可抵免的部分
    carry_in: List[List] = field(default_factory=list)   # [[year, amount], ...]
    credit: Decimal = ZERO
    credit_from_carry: Decimal = ZERO
    carry_out: List[List] = field(default_factory=list)
    expired: Decimal = ZERO

    @property
    def id_taxable(self) -> Decimal:  # 利息股息红利 应纳税所得额
        return max(ZERO, self.interest_cny + self.dividend_cny)

    @property
    def id_tax(self) -> Decimal:
        return q2(self.id_taxable * TAX_RATE)

    @property
    def tr_tax(self) -> Decimal:
        return q2(self.tr_taxable * TAX_RATE)

    @property
    def limit(self) -> Decimal:  # 只含其他分类所得；减免税额按 0
        return self.id_tax + self.tr_tax

    @property
    def foreign_tax_creditable(self) -> Decimal:
        return self.tax_div_paid + self.tax_int_paid - self.tax_treaty_excess

    @property
    def payable(self) -> Decimal:
        return self.limit - self.credit


@dataclass
class Result:
    year: int
    fx_mode: str
    offset_mode: str
    countries: Dict[str, CountryResult]
    sales: List[Sale]
    income_rows: List[dict]
    warnings: Warnings


def compute(trades: List[Trade], cash: List[CashItem], rates: Rates, year: int,
            fx_mode: str = "year-end", offset_mode: str = "country",
            treaty_caps: Optional[Dict[str, Optional[Decimal]]] = None,
            carry_in: Optional[Dict[str, List[List]]] = None, opening=None,
            warn: Optional[Warnings] = None) -> Result:
    if fx_mode not in FX_MODES:
        raise InputError(f"汇率口径只能是 {', '.join(FX_MODES)}")
    if offset_mode not in OFFSET_MODES:
        raise InputError(f"互抵口径只能是 {', '.join(OFFSET_MODES)}")
    warn = warn if warn is not None else Warnings()
    caps = DEFAULT_TREATY_CAPS if treaty_caps is None else treaty_caps
    countries: Dict[str, CountryResult] = {}

    def C(code: str) -> CountryResult:
        if code not in countries:
            countries[code] = CountryResult(code)
        return countries[code]

    # 财产转让
    sales = run_fifo(trades, year, opening, warn)
    price_sales(sales, rates, fx_mode, year, warn)
    for s in sales:
        c = C(s.country)
        c.tr_income += s.income_cny
        c.tr_cost += s.cost_cny
        c.tr_fee += s.fee_cny
    for code, c in countries.items():
        mine = [s for s in sales if s.country == code]
        if offset_mode == "country":
            c.tr_taxable = max(ZERO, c.tr_income - c.tr_cost - c.tr_fee)
        else:
            c.tr_taxable = sum((max(ZERO, s.gain_cny) for s in mine), ZERO)

    # 利息、股息、工资、境外税
    income_rows = []
    div_by_country: Dict[str, Decimal] = defaultdict(lambda: ZERO)
    for it in sorted(cash, key=lambda x: x.date):
        if it.date.year != year:
            continue
        r, rd = rates.get(it.currency, fx_date(fx_mode, it.date, year), warn)
        cny = it.amount * r
        c = C(it.country)
        if it.kind == "interest":
            c.interest_cny += cny
        elif it.kind == "dividend":
            c.dividend_cny += cny
            div_by_country[it.country] += cny
        elif it.kind == "salary":
            c.salary_cny += cny
        elif it.kind == "tax":
            if it.tax_for == "dividend":
                c.tax_div_paid += cny
            elif it.tax_for == "salary":
                c.tax_salary_paid += cny
            else:
                c.tax_int_paid += cny
        income_rows.append({"date": it.date.isoformat(), "kind": it.kind, "tax_for": it.tax_for,
                            "country": it.country, "symbol": it.symbol, "currency": it.currency,
                            "amount": it.amount, "rate": r, "rate_date": rd.isoformat(),
                            "amount_cny": q2(cny), "desc": it.desc, "src": it.src})

    for code, c in countries.items():
        if c.interest_cny + c.dividend_cny < 0:
            warn.add(f"{cname(code)} 全年利息股息合计为负（多半是冲回比入账多），按 0 计，请核对账单")
        cap = caps.get(code)
        if cap is not None and c.tax_div_paid > 0:
            allowed = q2(div_by_country.get(code, ZERO) * cap)
            if c.tax_div_paid > allowed:
                c.tax_treaty_excess = c.tax_div_paid - allowed
                warn.add(f"{cname(code)} 股息预扣税 {q2(c.tax_div_paid)} 元超过协定税率 {cap:.0%} 对应的 "
                         f"{allowed} 元，超出的 {q2(c.tax_treaty_excess)} 元按协定不应征收，不能在国内抵免"
                         f"（公告2020年第3号 第四条），也不结转；常见原因是没交 W-8BEN，应向来源国申请退还")
        if c.salary_cny or c.tax_salary_paid:
            warn.add(f"{cname(code)} 有工资薪金 {q2(c.salary_cny)} 元，要和境内综合所得合并按 3%～45% "
                     f"累进税率算（公告2020年第3号 第二条），本工具不算；它的境外已缴税额 "
                     f"{q2(c.tax_salary_paid)} 元也没放进下面的抵免，综合所得部分的抵免限额请另算")

    # 抵免：分国不分项。先用本年税额，再按从早到晚用以前年度结转额
    carry_in = carry_in or {}
    for code in carry_in:
        C(code)
    for code, c in countries.items():
        avail_now = max(ZERO, q2(c.foreign_tax_creditable))
        olds = sorted([[y, a] for y, a in carry_in.get(code, []) if y >= year - CARRY_YEARS and y < year])
        for y, a in carry_in.get(code, []):
            if y < year - CARRY_YEARS:
                warn.add(f"{cname(code)} {y} 年结转的 {a} 元已超过 5 年，不能再抵")
        c.carry_in = [list(x) for x in olds]
        room = c.limit
        use_now = min(room, avail_now)
        room -= use_now
        for o in olds:
            u = min(room, o[1])
            o[1] -= u
            room -= u
            c.credit_from_carry += u
        c.credit = use_now + c.credit_from_carry
        left = [[y, a] for y, a in olds if a > 0]
        # 年末：最早那年（year-5）已用满 5 年，没抵完的作废
        c.expired = sum((a for y, a in left if y <= year - CARRY_YEARS), ZERO)
        c.carry_out = [[y, a] for y, a in left if y > year - CARRY_YEARS]
        if avail_now - use_now > 0:
            c.carry_out.append([year, avail_now - use_now])
    return Result(year, fx_mode, offset_mode, dict(sorted(countries.items())), sales, income_rows, warn)


# ---------------------------------------------------------------- 输出
# 行次和项目名取自《境外所得个人所得税抵免明细表》（国家税务总局 12366 表样），只列本工具算得出的行
FORM_ROWS = [
    ("三、利息、股息、红利所得", None, None),
    ("18", "（一）应纳税所得额", lambda c: c.id_taxable),
    ("19", "（二）应纳税额", lambda c: c.id_tax),
    ("20", "（三）减免税额", lambda c: ZERO),
    ("21", "（四）抵免限额", lambda c: c.id_tax),
    ("五、财产转让所得", None, None),
    ("26", "（一）收入", lambda c: c.tr_income),
    ("27", "（二）财产原值", lambda c: c.tr_cost),
    ("28", "（三）合理税费", lambda c: c.tr_fee),
    ("29", "（四）应纳税所得额", lambda c: c.tr_taxable),
    ("30", "（五）应纳税额", lambda c: c.tr_tax),
    ("31", "（六）减免税额", lambda c: ZERO),
    ("32", "（七）抵免限额", lambda c: c.tr_tax),
    ("九、本年可抵免限额合计", None, None),
    ("45", "本年可抵免限额合计（只含上面两类；有工资薪金的另加综合所得部分）", lambda c: c.limit),
    ("46", "一、以前年度结转抵免额", lambda c: sum((a for _y, a in c.carry_in), ZERO)),
    ("52", "二、本年境外已纳税额（不含工资薪金对应部分）", lambda c: c.tax_div_paid + c.tax_int_paid),
    ("—", "　其中：超协定税率、不可抵免部分（待核栏，表上无此行）", lambda c: c.tax_treaty_excess),
    ("54", "三、本年抵免额（境外所得已纳所得税抵免额）", lambda c: c.credit),
    ("55", "四、可结转以后年度抵免额", lambda c: sum((a for _y, a in c.carry_out), ZERO)),
]


def fmt(x: Decimal) -> str:
    return f"{q2(x):,.2f}"


def draft_table(res: Result) -> List[List[str]]:
    codes = list(res.countries)
    rows = []
    for no, name, fn in FORM_ROWS:
        if fn is None:
            rows.append([no] + [""] * (len(codes) + 2))
            continue
        vals = [q2(fn(res.countries[c])) for c in codes]
        rows.append([no, name] + [fmt(v) for v in vals] + [fmt(sum(vals, ZERO))])
    return rows


def render_markdown(res: Result, inputs: List[str]) -> str:
    codes = list(res.countries)
    L = []
    L.append(f"# {res.year} 年度境外所得申报草稿（盈透账单 + 手填收入）")
    L.append("")
    L.append(f"> ⚠️ **{DISCLAIMER}。**")
    L.append("> 本草稿只按公开政策条文做算术，口径有分歧的地方都写在下面“假设与提醒”里。"
             "汇率要用你自己抄录的中国外汇交易中心人民币汇率中间价，样例汇率是假的。")
    L.append("")
    L.append("## 测算口径")
    L.append("")
    L.append(f"- 纳税年度：{res.year}（申报期为次年 3 月 1 日至 6 月 30 日，公告2020年第3号 第七条）")
    L.append(f"- 汇率口径：`{res.fx_mode}`，{FX_MODES[res.fx_mode]}")
    L.append(f"- 股票盈亏互抵：`{res.offset_mode}`，{OFFSET_MODES[res.offset_mode]}（以当地税务机关为准）")
    L.append("- 成本：同一代码按先进先出（FIFO）配对，买入佣金计入原值，卖出佣金和规费计入合理税费")
    L.append(f"- 税率：利息股息红利所得、财产转让所得均 20%；境外已缴税额按国家（地区）分别在抵免限额内抵免，"
             f"超出部分结转以后 {CARRY_YEARS} 年")
    L.append(f"- 输入：{'；'.join(inputs)}")
    L.append("")
    total_limit = sum((c.limit for c in res.countries.values()), ZERO)
    total_credit = sum((c.credit for c in res.countries.values()), ZERO)
    L.append("## 一句话结论")
    L.append("")
    L.append(f"其他分类所得（利息股息红利 + 财产转让）应纳税额合计 **{fmt(total_limit)} 元**，"
             f"境外已缴可抵 **{fmt(total_credit)} 元**，测算应补税 **{fmt(total_limit - total_credit)} 元**"
             f"（不含工资薪金，见下）。")
    L.append("")
    L.append("## 申报草稿（按《境外所得个人所得税抵免明细表》行次，单位：元）")
    L.append("")
    head = ["行次", "项目"] + [cname(c) for c in codes] + ["合计"]
    L.append("| " + " | ".join(head) + " |")
    L.append("|" + "---|" * len(head))
    for row in draft_table(res):
        if row[1] == "" and not row[0][0].isdigit():
            L.append(f"| **{row[0]}** |" + " |" * (len(head) - 1))
        else:
            L.append("| " + " | ".join(row) + " |")
    L.append("")
    L.append("在个税 App / 自然人电子税务局里大致这样填（按公开操作指引整理，栏目名以页面实际为准，待核）：")
    L.append("")
    L.append("1. 综合所得年度汇算 → “取得了境外所得” → 开始申报。")
    L.append("2. “其他项目所得”：利息股息红利所得、财产转让所得各填上表第 18 行、第 29 行的应纳税所得额（境外部分）。")
    L.append("3. “境外已缴税额可抵免额” → 本年度各国可抵免明细 → 选“其他分类所得” → 新增：每个国家（地区）"
             "各填一条，“所得项目”“该国（地区）收入”对应上表第 18 行 / 第 26 行（财产转让收入、原值、税费"
             "是否分栏待核）。")
    L.append("4. “本期实际可抵免额计算” → 编辑：“本年境外已纳税额”填第 52 行，“本年抵免额”填第 54 行；"
             "以前年度结转填第 46 行。")
    L.append("5. 上传境外完税证明或纳税记录（盈透年度税表上的预扣税、券商流水等，公告2020年第3号 第十条），"
             "没有凭证的不予抵免。")
    L.append("")
    L.append("## 应补税（按国家）")
    L.append("")
    L.append("| 国家（地区） | 应纳税额（限额） | 本年境外可抵税额 | 用以前年度结转 | 本年抵免额 | 应补税 | 结转以后年度 | 本年作废 |")
    L.append("|---|---|---|---|---|---|---|---|")
    for code, c in res.countries.items():
        carry_txt = "；".join(f"{y} 年 {fmt(a)}" for y, a in c.carry_out) or "0"
        L.append(f"| {cname(code)} | {fmt(c.limit)} | {fmt(c.foreign_tax_creditable)} | "
                 f"{fmt(c.credit_from_carry)} | {fmt(c.credit)} | {fmt(c.payable)} | {carry_txt} | {fmt(c.expired)} |")
    L.append("")
    sal = {k: c for k, c in res.countries.items() if c.salary_cny or c.tax_salary_paid}
    L.append("## 工资薪金（只提示，不计算）")
    L.append("")
    if sal:
        L.append("境外工资薪金要并入综合所得，和境内工资一起按 3%～45% 累进税率算全年税；综合所得部分的"
                 "抵免限额 = 中国境内境外综合所得应纳税额 × 该国（地区）综合所得收入额 ÷ 境内境外综合所得收入额"
                 "合计（公告2020年第3号 第三条）。把下面的数填进“综合所得 → 境外收入”，再让系统算。")
        L.append("")
        L.append("| 国家（地区） | 境外工资薪金收入（折人民币） | 境外已缴工资税（折人民币） |")
        L.append("|---|---|---|")
        for code, c in sal.items():
            L.append(f"| {cname(code)} | {fmt(c.salary_cny)} | {fmt(c.tax_salary_paid)} |")
    else:
        L.append("没有录入工资薪金。")
    L.append("")
    L.append("## 股票卖出明细（先进先出）")
    L.append("")
    if res.sales:
        L.append("| 卖出日 | 代码 | 国家（地区） | 股数 | 收入(原币) | 原值(原币) | 税费(原币) | 收入(元) | 原值(元) | 税费(元) | 盈亏(元) | 配对的买入批次 |")
        L.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
        for s in res.sales:
            lots = "；".join(f"{d.isoformat()} 买 {q.normalize():f} 股" for d, q, _c in s.lots)
            L.append(f"| {s.date.isoformat()} | {s.symbol} | {s.country} | {s.qty.normalize():f} | "
                     f"{fmt(s.proceeds)} {s.currency} | {fmt(s.cost)} | {fmt(s.fee)} | {fmt(s.income_cny)} | "
                     f"{fmt(s.cost_cny)} | {fmt(s.fee_cny)} | {fmt(s.gain_cny)} | {lots} |")
    else:
        L.append("本年度没有卖出。")
    L.append("")
    L.append("## 假设与提醒")
    L.append("")
    fixed = [
        "所得来源国家（地区）：股息和股票转让按发行人所在国（Flex 的 issuerCountryCode）归类，没有时按上市交易所/币种推定；"
        "券商利息按 --interest-country（默认 US，即开户主体所在地，请按自己的账户主体核对）。",
        "股票转让盈亏能不能在同一国家（地区）内全年相抵，各地执行口径不完全一样，以当地税务机关为准；"
        "想看不相抵的结果，加 --offset none 再跑一次对比。",
        "汇率口径：个人所得税法实施条例第三十二条写的是“上一月最后一日”中间价，年度汇算补税部分按“上一纳税年度最后一日”"
        "中间价；境外所得具体用哪种，以当地税务机关为准，可用 --fx 切换对比。",
        "减免税额按 0 计；税收饶让（公告2020年第3号 第五条）没有处理。",
        "只算股票和 ETF（assetCategory=STK）。期权、期货、债券买卖、外汇兑换差价、拆股合股等公司行动本工具不处理。",
    ]
    for w in fixed + list(res.warnings):
        L.append(f"- {w}")
    L.append("")
    L.append(f"> ⚠️ {DISCLAIMER}。")
    L.append("")
    return "\n".join(L)


def write_csvs(res: Result, outdir: Path, stem: str) -> List[Path]:
    paths = []
    p = outdir / f"{stem}_草稿.csv"
    codes = list(res.countries)
    with open(p, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow([f"# {DISCLAIMER}"])
        w.writerow(["行次", "项目"] + [cname(c) for c in codes] + ["合计"])
        for row in draft_table(res):
            w.writerow([x.replace(",", "") if i >= 2 else x for i, x in enumerate(row)])
    paths.append(p)
    p = outdir / f"{stem}_卖出明细.csv"
    with open(p, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["卖出日", "代码", "国家地区", "币种", "股数", "收入原币", "原值原币", "税费原币",
                    "收入元", "原值元", "税费元", "盈亏元", "配对批次"])
        for s in res.sales:
            w.writerow([s.date, s.symbol, s.country, s.currency, s.qty, q2(s.proceeds), q2(s.cost),
                        q2(s.fee), q2(s.income_cny), q2(s.cost_cny), q2(s.fee_cny), q2(s.gain_cny),
                        ";".join(f"{d}x{q}" for d, q, _ in s.lots)])
    paths.append(p)
    p = outdir / f"{stem}_收入和税明细.csv"
    with open(p, "w", encoding="utf-8-sig", newline="") as f:
        cols = ["date", "kind", "tax_for", "country", "symbol", "currency", "amount", "rate",
                "rate_date", "amount_cny", "desc", "src"]
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in res.income_rows:
            w.writerow(r)
    paths.append(p)
    p = outdir / f"{stem}_结转到下年.csv"
    with open(p, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["country", "year", "amount"])
        for code, c in res.countries.items():
            for y, a in c.carry_out:
                w.writerow([code, y, q2(a)])
    paths.append(p)
    return paths


# ---------------------------------------------------------------- 命令行
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="ibkr_tax.py",
        description=f"盈透 Flex XML + 手填 CSV → 境外所得申报草稿。{DISCLAIMER}。")
    ap.add_argument("--year", type=int, required=True, help="纳税年度，如 2026")
    ap.add_argument("--xml", action="append", default=[], type=Path,
                    help="盈透 Flex Query XML，可传多个（把以前年度的也传进来，先进先出才配得上早年买入）")
    ap.add_argument("--manual", type=Path, help="手填 CSV：港卡利息、海外工资等")
    ap.add_argument("--rates", type=Path, required=True, help="汇率表 CSV：date,currency,rate[,unit]")
    ap.add_argument("--fx", choices=list(FX_MODES), default="year-end", help="汇率口径")
    ap.add_argument("--offset", choices=list(OFFSET_MODES), default="country", help="股票盈亏互抵口径")
    ap.add_argument("--country-map", type=Path, help="代码 → 国家（地区）对照 CSV：symbol,country")
    ap.add_argument("--interest-country", default="US", help="券商利息算哪个国家（地区），默认 US")
    ap.add_argument("--opening-lots", type=Path, help="期初持仓 CSV：symbol,currency,country,date,qty,cost")
    ap.add_argument("--carry-in", type=Path, help="以前年度没抵完的境外税 CSV：country,year,amount")
    ap.add_argument("--treaty-cap", action="append", default=[],
                    help="股息协定限制税率，如 US=0.10（默认就是这个）、US=none 关掉")
    ap.add_argument("-o", "--out", type=Path, default=Path("out"), help="输出目录")
    ap.add_argument("--version", action="version", version=__version__)
    a = ap.parse_args(argv)
    warn = Warnings()
    try:
        if not a.xml and not a.manual:
            raise InputError("至少给一个 --xml 或 --manual")
        cmap = load_country_map(a.country_map)
        trades, cash = [], []
        for x in a.xml:
            t, c = parse_flex(x, cmap, a.interest_country.upper(), warn)
            trades += t
            cash += c
        if a.manual:
            cash += parse_manual(a.manual)
        opening = parse_opening_lots(a.opening_lots) if a.opening_lots else None
        res = compute(trades, cash, Rates.load(a.rates), a.year, a.fx, a.offset,
                      parse_treaty_caps(a.treaty_cap), parse_carry(a.carry_in), opening, warn)
    except (InputError, OSError) as e:
        print(f"出错：{e}", file=sys.stderr)
        return 2
    a.out.mkdir(parents=True, exist_ok=True)
    stem = f"境外所得草稿_{a.year}_{a.fx}"
    inputs = [p.name for p in a.xml] + ([a.manual.name] if a.manual else []) + [f"汇率 {a.rates.name}"]
    md = a.out / f"{stem}.md"
    md.write_text(render_markdown(res, inputs), encoding="utf-8")
    paths = [md] + write_csvs(res, a.out, stem)
    total = sum((c.payable for c in res.countries.values()), ZERO)
    print(f"{DISCLAIMER}。")
    print(f"{a.year} 年其他分类所得测算应补税 {fmt(total)} 元（汇率口径 {a.fx}，互抵口径 {a.offset}）")
    for p in paths:
        print(f"  输出：{p}")
    if warn:
        print(f"  有 {len(warn)} 条提醒，见报告“假设与提醒”")
    return 0


if __name__ == "__main__":
    sys.exit(main())
