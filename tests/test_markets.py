"""Offline tests for the market/economy overlay: parsers and the pricing signals."""
import math

from uct import markets, overlay


def test_parse_yahoo_chart_skips_gaps():
    payload = {"chart": {"result": [{
        "meta": {"gmtoffset": -18000},
        "timestamp": [1765981800, 1766068200, 1766154600],
        "indicators": {"quote": [{"close": [80.0, None, 82.5], "volume": [100, 0, 300]}],
                       "adjclose": [{"adjclose": [79.5, None, 82.5]}]}}]}}
    rows = markets.parse_yahoo_chart(payload)
    assert [r[0] for r in rows] == ["2025-12-17", "2025-12-19"]
    assert rows[0][1:] == (80.0, 79.5, 100)


def test_parse_stooq_and_fred():
    assert markets.parse_stooq_csv("Date,Open,High,Low,Close,Volume\n2026-12-16,1,2,0.5,1.5,1000\n") == [("2026-12-16", 1.5, 1.5, 1000)]
    assert markets.parse_fred_csv("observation_date,DGS10\n2026-12-15,4.1\n2026-12-16,.\n") == [("2026-12-15", 4.1)]


def test_parse_sec_facts_frames_and_share_classes():
    payload = {"facts": {
        "us-gaap": {
            "Revenues": {"units": {"USD": [
                {"val": 100, "frame": "CY2025Q3", "end": "2025-09-30", "form": "10-Q", "filed": "2025-11-01"},
                {"val": 300, "end": "2025-09-30", "form": "10-Q", "filed": "2025-11-01"},  # YTD, no frame
            ]}},
            "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [
                {"val": 101, "frame": "CY2025Q3", "end": "2025-09-30", "form": "10-Q/A", "filed": "2025-12-01"},
            ]}},
            "InventoryNet": {"units": {"USD": [{"val": 50, "frame": "CY2025Q3I", "end": "2025-09-30", "filed": "2025-11-01"}]}},
        },
        "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [
            {"val": 10, "end": "2025-10-25", "accn": "a1", "form": "10-Q", "filed": "2025-11-01"},
            {"val": 5, "end": "2025-10-25", "accn": "a1", "form": "10-Q", "filed": "2025-11-01"},
        ]}}},
    }}
    rows = {(r[0], r[1]): r for r in markets.parse_sec_facts(payload)}
    assert rows[("revenue", "CY2025Q3")][3] == 101          # newest filing wins
    assert rows[("inventory", "CY2025Q3I")][3] == 50
    assert rows[("shares", "2025-10-25")][3] == 15          # two share classes summed


def _row(d, lid, g, price, cell=(2022, "Honda", "Civic", "ex", "2wd", "30-60k")):
    return {"d": d, "lid": lid, "g": g, "price": price, "cell": cell}


def test_same_car_index_ignores_new_arrivals():
    rows = [_row("2026-12-01", 1, "KMX", 20000), _row("2026-12-01", 2, "CVNA", 21000),
            _row("2026-12-02", 1, "KMX", 19000), _row("2026-12-02", 3, "KMX", 50000),  # new car: ignored
            _row("2026-12-02", 2, "CVNA", 21000)]
    sig = {(s["date"], s["dealer_group"]): s for s in overlay.pricing_signals(rows)}
    assert sig[("2026-12-01", "KMX")]["same_car_index"] == 100.0
    assert math.isclose(sig[("2026-12-02", "KMX")]["same_car_index"], 95.0, rel_tol=1e-3)
    assert sig[("2026-12-02", "KMX")]["pct_cut"] == 100.0
    assert sig[("2026-12-02", "CVNA")]["same_car_index"] == 100.0


def test_pearson_and_fold_model():
    assert math.isclose(overlay.pearson([1, 2, 3, 4], [2, 4, 6, 8]), 1.0)
    assert overlay.pearson([1, 2], [1, 2]) is None
    assert overlay.fold_model("F150 SuperCrew Cab") == "F-150"
    assert overlay.fold_model("Silverado 2500HD") == "Silverado 2500HD"
