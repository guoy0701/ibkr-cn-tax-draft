#!/usr/bin/env python3
"""ibkr-cn-tax-draft 测试。运行：python test_ibkr_tax.py"""
import datetime as dt
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ibkr_tax as T  # noqa: E402

d = dt.date


def tr(date, sym, qty, price, fee="0", cur="USD", country="US", when=""):
    qty, price = D(str(qty)), D(str(price))
    return T.Trade(when or date.isoformat(), date, sym, cur, country, qty, abs(qty * price), D(fee), "t")


def flat_rates(**cur_rate):
    """每个币种一个固定汇率（从 2000 年起）"""
    return T.Rates([(d(2000, 1, 1), c, D(str(r))) for c, r in cur_rate.items()])


class FifoTest(unittest.TestCase):
    def test_partial_sell_uses_oldest_lot_first(self):
        trades = [tr(d(2026, 1, 5), "AAA", 100, 10, fee="1"),
                  tr(d(2026, 2, 5), "AAA", 100, 20, fee="1"),
                  tr(d(2026, 3, 5), "AAA", -150, 30, fee="2")]
        s, = T.run_fifo(trades, 2026)
        self.assertEqual(s.qty, 150)
        # 第一批 100 股全用（1000+1），第二批用 50/100（(2000+1)/2）
        self.assertEqual(s.cost, D("1001") + D("2001") / 2)
        self.assertEqual([(x[0], x[1]) for x in s.lots], [(d(2026, 1, 5), 100), (d(2026, 2, 5), 50)])

    def test_remaining_lot_carries_to_next_sell(self):
        trades = [tr(d(2026, 1, 5), "AAA", 100, 10),
                  tr(d(2026, 3, 5), "AAA", -30, 12),
                  tr(d(2026, 4, 5), "AAA", -70, 12)]
        s1, s2 = T.run_fifo(trades, 2026)
        self.assertEqual(s1.cost, D(300))
        self.assertEqual(s2.cost, D(700))

    def test_prior_year_buy_and_prior_year_sell(self):
        trades = [tr(d(2025, 1, 5), "AAA", 100, 10),
                  tr(d(2025, 6, 5), "AAA", -40, 11),   # 2025 年卖的，不进 2026 明细，但要消耗持仓
                  tr(d(2026, 3, 5), "AAA", -60, 12)]
        s, = T.run_fifo(trades, 2026)
        self.assertEqual((s.qty, s.cost), (D(60), D(600)))

    def test_same_symbol_different_currency_kept_apart(self):
        trades = [tr(d(2026, 1, 5), "X", 10, 1, cur="USD"),
                  tr(d(2026, 1, 6), "X", 10, 9, cur="HKD", country="HK"),
                  tr(d(2026, 2, 5), "X", -10, 2, cur="USD")]
        s, = T.run_fifo(trades, 2026)
        self.assertEqual(s.cost, D(10))

    def test_selling_more_than_held_is_an_error(self):
        with self.assertRaises(T.InputError):
            T.run_fifo([tr(d(2026, 3, 5), "AAA", -10, 12)], 2026)

    def test_opening_lots(self):
        opening = [("AAA", "USD", "US", T.Lot(d(2023, 5, 1), D(10), D(80)))]
        s, = T.run_fifo([tr(d(2026, 3, 5), "AAA", -10, 12)], 2026, opening)
        self.assertEqual(s.cost, D(80))


class OffsetTest(unittest.TestCase):
    def setUp(self):
        self.trades = [tr(d(2026, 1, 5), "AAA", 100, 10), tr(d(2026, 2, 5), "AAA", -100, 15),  # +500
                       tr(d(2026, 1, 5), "BBB", 100, 10), tr(d(2026, 2, 5), "BBB", -100, 8),   # -200
                       tr(d(2026, 1, 5), "HKX", 100, 10, cur="HKD", country="HK"),
                       tr(d(2026, 2, 5), "HKX", -100, 7, cur="HKD", country="HK")]             # -300 HK
        self.rates = flat_rates(USD=7, HKD="0.9")

    def test_same_country_gain_and_loss_offset(self):
        res = T.compute(self.trades, [], self.rates, 2026, offset_mode="country")
        us, hk = res.countries["US"], res.countries["HK"]
        self.assertEqual(us.tr_taxable, D(300 * 7))         # (500-200)×7
        self.assertEqual(us.tr_tax, D("420.00"))
        self.assertEqual(hk.tr_taxable, 0)                  # 香港亏损不能抵美国盈利
        self.assertEqual(hk.tr_income - hk.tr_cost, D(-270))

    def test_no_offset_mode(self):
        res = T.compute(self.trades, [], self.rates, 2026, offset_mode="none")
        self.assertEqual(res.countries["US"].tr_taxable, D(500 * 7))

    def test_net_loss_year_is_zero_not_negative(self):
        trades = [tr(d(2026, 1, 5), "BBB", 100, 10), tr(d(2026, 2, 5), "BBB", -100, 8)]
        res = T.compute(trades, [], self.rates, 2026)
        self.assertEqual(res.countries["US"].tr_taxable, 0)
        self.assertEqual(res.countries["US"].payable, 0)


def item(date, kind, amt, country="US", cur="USD", tax_for=""):
    return T.CashItem(date, kind, country, cur, D(str(amt)), "AAA" if kind != "interest" else "", tax_for)


class CreditTest(unittest.TestCase):
    rates = flat_rates(USD=7, HKD="0.9")

    def test_dividend_withholding_credit_within_limit(self):
        cash = [item(d(2026, 3, 1), "dividend", 100), item(d(2026, 3, 1), "tax", 10, tax_for="dividend")]
        c = T.compute([], cash, self.rates, 2026).countries["US"]
        self.assertEqual(c.id_tax, D("140.00"))      # 100×7×20%
        self.assertEqual(c.credit, D("70.00"))       # 10×7
        self.assertEqual(c.payable, D("70.00"))
        self.assertEqual(c.carry_out, [])

    def test_treaty_cap_excess_not_creditable(self):
        cash = [item(d(2026, 3, 1), "dividend", 100), item(d(2026, 3, 1), "tax", 30, tax_for="dividend")]
        res = T.compute([], cash, self.rates, 2026)
        c = res.countries["US"]
        self.assertEqual(c.tax_treaty_excess, D("140.00"))   # (30-10)×7
        self.assertEqual(c.credit, D("70.00"))
        self.assertEqual(c.carry_out, [])                     # 超协定部分也不结转
        self.assertTrue(any("W-8BEN" in w for w in res.warnings))
        res2 = T.compute([], cash, self.rates, 2026, treaty_caps={})
        self.assertEqual(res2.countries["US"].credit, D("140.00"))  # 关掉上限后按限额抵

    def test_excess_over_limit_carries_forward(self):
        # 香港没有协定上限：利息 100 HKD 被扣 30 HKD（假设），限额 18 元
        cash = [item(d(2026, 3, 1), "interest", 100, "HK", "HKD"),
                item(d(2026, 3, 1), "tax", 30, "HK", "HKD", tax_for="interest")]
        c = T.compute([], cash, self.rates, 2026).countries["HK"]
        self.assertEqual(c.limit, D("18.00"))
        self.assertEqual(c.credit, D("18.00"))
        self.assertEqual(c.carry_out, [[2026, D("9.00")]])

    def test_carry_in_used_oldest_first_and_expiry(self):
        trades = [tr(d(2026, 1, 5), "AAA", 100, 10), tr(d(2026, 2, 5), "AAA", -100, 15)]  # 应纳 700
        carry = {"US": [[2020, D(999)], [2021, D(300)], [2023, D(500)]]}
        res = T.compute(trades, [], self.rates, 2026, carry_in=carry)
        c = res.countries["US"]
        self.assertEqual(c.limit, D("700.00"))
        self.assertEqual(c.credit_from_carry, D(700))       # 2021 的 300 + 2023 的 400
        self.assertEqual(c.carry_out, [[2023, D(100)]])
        self.assertTrue(any("2020" in w for w in res.warnings))  # 2020 已超过 5 年

    def test_carry_from_year_minus_5_expires_at_year_end(self):
        res = T.compute([], [item(d(2026, 3, 1), "dividend", 10)], self.rates, 2026,
                        carry_in={"US": [[2021, D(50)]]})
        c = res.countries["US"]
        self.assertEqual(c.credit_from_carry, D("14.00"))
        self.assertEqual(c.expired, D(36))
        self.assertEqual(c.carry_out, [])

    def test_salary_is_only_listed(self):
        cash = [item(d(2026, 3, 31), "salary", 1000, "GB", "USD"),
                item(d(2026, 3, 31), "tax", 200, "GB", "USD", tax_for="salary")]
        res = T.compute([], cash, self.rates, 2026)
        c = res.countries["GB"]
        self.assertEqual((c.salary_cny, c.tax_salary_paid, c.limit, c.credit), (D(7000), D(1400), 0, 0))


class FxModeTest(unittest.TestCase):
    rates = T.Rates([(d(2025, 12, 31), "USD", D("7.0")), (d(2026, 1, 31), "USD", D("7.1")),
                     (d(2026, 5, 31), "USD", D("7.2")), (d(2026, 6, 15), "USD", D("7.25")),
                     (d(2026, 12, 31), "USD", D("7.3"))])
    trades = [tr(d(2026, 2, 10), "AAA", 100, 10), tr(d(2026, 6, 15), "AAA", -100, 12)]

    def test_year_end(self):
        s = T.compute(self.trades, [], self.rates, 2026, fx_mode="year-end").sales[0]
        self.assertEqual((s.income_cny, s.cost_cny), (D("8760.0"), D("7300.0")))

    def test_prev_month_end(self):
        s = T.compute(self.trades, [], self.rates, 2026, fx_mode="prev-month-end").sales[0]
        # 卖出 6 月 → 用 5-31 的 7.2；买入 2 月 → 用 1-31 的 7.1
        self.assertEqual((s.income_cny, s.cost_cny), (D("8640.0"), D("7100.0")))

    def test_txn_date(self):
        s = T.compute(self.trades, [], self.rates, 2026, fx_mode="txn-date").sales[0]
        self.assertEqual((s.income_cny, s.cost_cny), (D("8700.00"), D("7100.0")))  # 买入日没有，借 1-31

    def test_switch_changes_tax(self):
        a = T.compute(self.trades, [], self.rates, 2026, fx_mode="year-end").countries["US"].tr_tax
        b = T.compute(self.trades, [], self.rates, 2026, fx_mode="prev-month-end").countries["US"].tr_tax
        self.assertEqual((a, b), (D("292.00"), D("308.00")))

    def test_dividend_converted_by_mode(self):
        cash = [item(d(2026, 6, 15), "dividend", 100)]
        a = T.compute([], cash, self.rates, 2026, fx_mode="year-end").countries["US"].dividend_cny
        b = T.compute([], cash, self.rates, 2026, fx_mode="prev-month-end").countries["US"].dividend_cny
        self.assertEqual((a, b), (D("730.0"), D("720.0")))

    def test_unit_100_and_missing_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "r.csv"
            p.write_text("date,currency,rate,unit\n2026-12-31,JPY,4.80,100\n", encoding="utf-8")
            r = T.Rates.load(p)
            self.assertEqual(r.get("JPY", d(2026, 12, 31))[0], D("0.048"))
            with self.assertRaises(T.InputError):
                r.get("JPY", d(2026, 1, 1))
            with self.assertRaises(T.InputError):
                r.get("EUR", d(2026, 12, 31))


class FlexParseTest(unittest.TestCase):
    def test_parse_sample_and_skip_rows(self):
        subprocess.run([sys.executable, str(HERE / "make_sample.py")], check=True, capture_output=True)
        w = T.Warnings()
        trades, cash = T.parse_flex(HERE / "sample" / "flex_2026_SAMPLE.xml", {}, "US", w)
        self.assertEqual(len(trades), 6)  # 汇总行和期权被跳过
        self.assertEqual(sum(1 for t in trades if t.qty < 0), 3)
        self.assertTrue(any("OPT" in x for x in w))
        kinds = sorted(c.kind for c in cash)
        self.assertEqual(kinds, ["dividend", "dividend", "interest", "tax", "tax"])
        tax = [c for c in cash if c.kind == "tax"]
        self.assertEqual(sorted(c.amount for c in tax), [D("2.70"), D("3.00")])  # 负数转成已缴正数
        self.assertTrue(all(c.tax_for == "dividend" for c in tax))

    def test_missing_issuer_country_falls_back_with_warning(self):
        xml = ('<FlexQueryResponse><FlexStatements><FlexStatement><Trades>'
               '<Trade assetCategory="STK" symbol="ZZZ" currency="HKD" listingExchange="SEHK" '
               'tradeDate="20260105" quantity="10" proceeds="-100" ibCommission="-1" buySell="BUY"/>'
               '</Trades></FlexStatement></FlexStatements></FlexQueryResponse>')
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "x.xml"
            p.write_text(xml, encoding="utf-8")
            w = T.Warnings()
            t, = T.parse_flex(p, {}, "US", w)[0]
            self.assertEqual((t.country, t.money, t.fee), ("HK", D(100), D(1)))
            self.assertTrue(any("推定" in x for x in w))
            t2, = T.parse_flex(p, {"ZZZ": "KY"}, "US", T.Warnings())[0]
            self.assertEqual(t2.country, "KY")

    def test_cli_end_to_end(self):
        subprocess.run([sys.executable, str(HERE / "make_sample.py")], check=True, capture_output=True)
        s = HERE / "sample"
        with tempfile.TemporaryDirectory() as tmp:
            r = subprocess.run([sys.executable, str(HERE / "ibkr_tax.py"), "--year", "2026",
                                "--xml", str(s / "flex_2025_SAMPLE.xml"), "--xml", str(s / "flex_2026_SAMPLE.xml"),
                                "--manual", str(s / "manual_2026_SAMPLE.csv"),
                                "--rates", str(s / "rates_SAMPLE_假汇率.csv"), "-o", tmp],
                               capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(r.returncode, 0, r.stderr)
            md = next(Path(tmp).glob("*.md")).read_text(encoding="utf-8")
            self.assertIn(T.DISCLAIMER, md.splitlines()[2])          # 醒目写在开头
            self.assertIn("| 29 | （四）应纳税所得额 |", md)
            self.assertIn("2025-03-10 买 100 股；2026-01-15 买 20 股", md)
            self.assertEqual(len(list(Path(tmp).glob("*.csv"))), 4)
            # 只给 2026 的 XML：2025 年买入找不到，应报错退出而不是瞎算
            r2 = subprocess.run([sys.executable, str(HERE / "ibkr_tax.py"), "--year", "2026",
                                 "--xml", str(s / "flex_2026_SAMPLE.xml"),
                                 "--rates", str(s / "rates_SAMPLE_假汇率.csv"), "-o", tmp],
                                capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(r2.returncode, 2)
            self.assertIn("opening-lots", r2.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=1)
