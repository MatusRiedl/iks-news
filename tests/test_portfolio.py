from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch

from market_digest_bot import claude_client, portfolio
from market_digest_bot.models import (
    Portfolio,
    PortfolioPosition,
    RecommendationContext,
    ReturnEstimate,
)

DAY1 = date(2026, 10, 20)
DAY2 = date(2026, 10, 21)
PRICES = {"VT": 120.0, "MSFT": 400.0, "GLD": 250.0, "BTC-USD": 60000.0, "QQQ": 500.0}


async def _fetch_prices(tickers: list[str]) -> dict[str, float | None]:
    return {ticker: PRICES.get(ticker) for ticker in tickers}


def _returns_payload(base: float = 7, low: float = -15, high: float = 22) -> dict:
    return {h: {"base": base * m, "low": low, "high": high * m} for h, m in (("y1", 1), ("y5", 5), ("y10", 10))}


def _position_payload(ticker: str, *, action: str = "Buy", status: str = "held", reason: str = "", **returns) -> dict:
    return {
        "action": action,
        "ticker": ticker,
        "name": f"{ticker} name",
        "thesis": f"{ticker} thesis.",
        "status": status,
        "change_reason": reason,
        "returns": _returns_payload(**returns),
    }


def _payload(positions: list[dict], removed: list[dict] | None = None) -> dict:
    return {
        "summary": "Stay the course.",
        "manager_styles": ["Warren Buffett", "Unknown Person"],
        "confidence": "medium",
        "positions": positions,
        "removed": removed or [],
    }


def _estimates() -> dict[str, ReturnEstimate]:
    return {h: ReturnEstimate(base=10, low=-20, high=30) for h in portfolio.HORIZONS}


def _held(ticker: str, *, action: str = "Buy", entry: float = 100.0) -> PortfolioPosition:
    return PortfolioPosition(
        action=action,
        ticker=ticker,
        name=f"{ticker} old name",
        thesis="Old thesis.",
        first_recommended=date(2026, 9, 1),
        entry_price=entry,
        returns=_estimates(),
        last_changed=date(2026, 9, 1),
    )


def _existing(*positions: PortfolioPosition) -> Portfolio:
    return Portfolio(
        reviewed_on=date(2026, 10, 19),
        summary="Old summary.",
        manager_styles=["Howard Marks"],
        confidence="high",
        positions=list(positions),
    )


def _inputs() -> portfolio.ReviewInputs:
    return portfolio.ReviewInputs(overview="Calm day.", headlines=[], indexes=[], context=RecommendationContext())


async def _merge(previous: Portfolio | None, payload: dict, *, today: date = DAY1) -> Portfolio:
    current = await _fetch_prices([p.ticker for p in previous.positions]) if previous else {}
    return await portfolio.merge_review(
        previous, payload, today=today, fetch_prices=_fetch_prices, current_prices=current
    )


class MergeReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_review_opens_positions_at_fetched_prices(self) -> None:
        result = await _merge(None, _payload([_position_payload(t, status="new") for t in ("VT", "MSFT", "GLD")]))

        self.assertEqual([p.ticker for p in result.positions], ["VT", "MSFT", "GLD"])
        self.assertEqual(result.positions[0].entry_price, 120.0)
        self.assertEqual(result.positions[0].first_recommended, DAY1)
        self.assertEqual(result.manager_styles, ["Warren Buffett"])
        self.assertEqual(result.reviewed_on, DAY1)
        self.assertEqual([c.kind for c in result.reviews[-1].changes], ["added"] * 3)

    async def test_held_pick_keeps_entry_date_and_price(self) -> None:
        previous = _existing(_held("VT", entry=100.0))

        result = await _merge(previous, _payload([_position_payload("VT", base=8)]))

        position = result.positions[0]
        self.assertEqual(position.first_recommended, date(2026, 9, 1))
        self.assertEqual(position.entry_price, 100.0)
        self.assertEqual(position.thesis, "VT thesis.")
        self.assertEqual(position.returns["y1"].base, 8)
        self.assertEqual(position.last_changed, date(2026, 9, 1))
        self.assertEqual(result.reviews[-1].changes, [])

    async def test_changed_held_pick_records_update(self) -> None:
        previous = _existing(_held("VT"))

        result = await _merge(previous, _payload([_position_payload("VT", status="changed", reason="New tariff regime.")]))

        self.assertEqual(result.positions[0].last_changed, DAY1)
        self.assertEqual(result.positions[0].first_recommended, date(2026, 9, 1))
        self.assertEqual(result.reviews[-1].changes[0].kind, "updated")

    async def test_removed_pick_moves_to_closed_with_exit_price(self) -> None:
        previous = _existing(_held("VT"), _held("QQQ", entry=400.0))

        result = await _merge(
            previous,
            _payload([_position_payload("VT")], removed=[{"ticker": "qqq", "reason": "Antitrust breakup."}]),
        )

        self.assertEqual([p.ticker for p in result.positions], ["VT"])
        closed = result.closed[-1]
        self.assertEqual((closed.ticker, closed.exit_price, closed.entry_price), ("QQQ", 500.0, 400.0))
        self.assertAlmostEqual(closed.result_percent, 25.0)
        self.assertEqual(closed.closed_on, DAY1)
        self.assertEqual(result.reviews[-1].changes[0].kind, "removed")

    async def test_action_change_closes_and_reopens(self) -> None:
        previous = _existing(_held("QQQ", entry=400.0))

        result = await _merge(
            previous,
            _payload([_position_payload("QQQ", action="Reduce", status="changed", reason="Margins peaked.")]),
        )

        position = result.positions[0]
        self.assertEqual((position.action, position.entry_price, position.first_recommended), ("Reduce", 500.0, DAY1))
        self.assertEqual(result.closed[-1].action, "Buy")
        change = result.reviews[-1].changes[0]
        self.assertEqual((change.kind, change.previous_action, change.action), ("action_changed", "Buy", "Reduce"))

    async def test_silently_omitted_pick_is_carried_over(self) -> None:
        previous = _existing(_held("VT"), _held("GLD"))

        with self.assertLogs("market_digest_bot", level="WARNING"):
            result = await _merge(previous, _payload([_position_payload("VT")]))

        self.assertEqual([p.ticker for p in result.positions], ["VT", "GLD"])
        self.assertEqual(result.closed, [])

    async def test_unknown_ticker_is_dropped(self) -> None:
        with self.assertLogs("market_digest_bot", level="WARNING"):
            result = await _merge(None, _payload([_position_payload("VT", status="new"), _position_payload("NOPE", status="new")]))

        self.assertEqual([p.ticker for p in result.positions], ["VT"])

    async def test_all_tickers_unknown_raises(self) -> None:
        with self.assertRaises(ValueError), self.assertLogs("market_digest_bot", level="WARNING"):
            await _merge(None, _payload([_position_payload("NOPE", status="new")]))

    async def test_low_above_base_is_rejected_for_new_pick(self) -> None:
        bad = _position_payload("MSFT", status="new", base=5, low=10)
        with self.assertLogs("market_digest_bot", level="WARNING"):
            result = await _merge(None, _payload([_position_payload("VT", status="new"), bad]))

        self.assertEqual([p.ticker for p in result.positions], ["VT"])

    async def test_out_of_range_estimates_keep_previous_for_held_pick(self) -> None:
        previous = _existing(_held("VT"))
        bad = _position_payload("VT", base=300, high=500)  # y10 high = 5000 > ceiling

        with self.assertLogs("market_digest_bot", level="WARNING"):
            result = await _merge(previous, _payload([bad]))

        self.assertEqual(result.positions[0].returns, _estimates())

    async def test_loss_below_minus_100_is_rejected(self) -> None:
        def flat(low: float) -> dict:
            return {h: {"base": -50, "low": low, "high": 10} for h in portfolio.HORIZONS}

        self.assertIsNone(portfolio._parse_returns(flat(-120)))
        self.assertIsNotNone(portfolio._parse_returns(flat(-100)))

    async def test_invalid_root_fields_raise(self) -> None:
        for broken in (
            {**_payload([_position_payload("VT")]), "confidence": "certain"},
            {**_payload([_position_payload("VT")]), "manager_styles": ["Nobody"]},
            {**_payload([_position_payload("VT")]), "summary": " "},
            {**_payload([]), "positions": []},
            {**_payload([_position_payload("VT", action="Hedge")])},
        ):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                await _merge(None, broken)

    async def test_review_history_is_capped(self) -> None:
        previous = _existing(_held("VT"))
        for day in range(70):
            previous = await _merge(previous, _payload([_position_payload("VT")]), today=date.fromordinal(DAY1.toordinal() + day))

        self.assertEqual(len(previous.reviews), 60)


class GetPortfolioTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        portfolio._last_failure.clear()
        portfolio._locks.clear()
        claude_client.configure(api_key="test-key")

    def tearDown(self) -> None:
        claude_client.configure(api_key=None)
        self._tmp.cleanup()

    def _claude(self, payload: dict) -> AsyncMock:
        return AsyncMock(return_value=json.dumps(payload))

    async def _get(self, today: date, *, inputs: portfolio.ReviewInputs | None = None) -> Portfolio | None:
        return await portfolio.get_portfolio(
            data_dir=self.data_dir,
            language="sk",
            today=today,
            fetch_prices=_fetch_prices,
            inputs=inputs if inputs is not None else _inputs(),
        )

    async def test_reviews_once_per_day_and_persists(self) -> None:
        claude = self._claude(_payload([_position_payload(t, status="new") for t in ("VT", "MSFT", "GLD")]))

        with patch.object(claude_client, "claude_json", claude):
            first = await self._get(DAY1)
            second = await self._get(DAY1)

        self.assertEqual(claude.await_count, 1)
        assert first is not None and second is not None
        self.assertEqual([p.ticker for p in second.positions], ["VT", "MSFT", "GLD"])
        self.assertEqual(second.positions[0].current_price, 120.0)
        self.assertTrue(portfolio.portfolio_path(self.data_dir, "sk").exists())

    async def test_next_day_reviews_again_with_history_in_prompt(self) -> None:
        claude = self._claude(_payload([_position_payload(t, status="new") for t in ("VT", "MSFT", "GLD")]))
        with patch.object(claude_client, "claude_json", claude):
            await self._get(DAY1)
            claude.return_value = json.dumps(_payload([_position_payload(t) for t in ("VT", "MSFT", "GLD")]))
            result = await self._get(DAY2)

        self.assertEqual(claude.await_count, 2)
        prompt = claude.await_args.kwargs["prompt"]
        self.assertIn("CURRENT PORTFOLIO (last reviewed 2026-10-20)", prompt)
        self.assertIn("Buy VT (VT name): since 2026-10-20 at 120.00, now 120.00 (+0.0%)", prompt)
        self.assertIn("RECENT REVIEWS", prompt)
        assert result is not None
        self.assertEqual(result.positions[0].first_recommended, DAY1)

    async def test_failed_review_keeps_old_portfolio_and_backs_off(self) -> None:
        good = self._claude(_payload([_position_payload(t, status="new") for t in ("VT", "MSFT", "GLD")]))
        with patch.object(claude_client, "claude_json", good):
            await self._get(DAY1)

        failing = AsyncMock(side_effect=claude_client.ClaudeResponseError("refused"))
        with patch.object(claude_client, "claude_json", failing), self.assertLogs("market_digest_bot", level="WARNING"):
            result = await self._get(DAY2)
            again = await self._get(DAY2)

        self.assertEqual(failing.await_count, 1, "a failed review must not retry immediately")
        assert result is not None and again is not None
        self.assertEqual(result.reviewed_on, DAY1)
        self.assertEqual([p.ticker for p in result.positions], ["VT", "MSFT", "GLD"])

    async def test_invalid_json_keeps_old_portfolio(self) -> None:
        with patch.object(claude_client, "claude_json", AsyncMock(return_value="not json")), self.assertLogs(
            "market_digest_bot", level="WARNING"
        ):
            result = await self._get(DAY1)

        self.assertIsNone(result)
        self.assertFalse(portfolio.portfolio_path(self.data_dir, "sk").exists())

    async def test_no_inputs_shows_stored_portfolio_without_review(self) -> None:
        portfolio.save_portfolio(portfolio.portfolio_path(self.data_dir, "sk"), _existing(_held("VT")))
        claude = AsyncMock()

        with patch.object(claude_client, "claude_json", claude):
            result = await portfolio.get_portfolio(
                data_dir=self.data_dir, language="sk", today=DAY2, fetch_prices=_fetch_prices, inputs=None
            )

        claude.assert_not_awaited()
        assert result is not None
        self.assertEqual(result.positions[0].current_price, 120.0)
        self.assertAlmostEqual(result.positions[0].change_since_entry_percent, 20.0)

    def test_review_not_due_without_claude(self) -> None:
        claude_client.configure(api_key=None)

        self.assertFalse(portfolio.review_due(self.data_dir, "sk", DAY1))

    def test_save_load_round_trip(self) -> None:
        path = portfolio.portfolio_path(self.data_dir, "sk")
        original = _existing(_held("VT"), _held("GLD", action="Avoid"))

        portfolio.save_portfolio(path, original)
        loaded = portfolio.load_portfolio(path)

        self.assertEqual(loaded, original)
        self.assertFalse(path.with_name(path.name + ".tmp").exists())

    def test_corrupt_state_loads_as_none(self) -> None:
        path = portfolio.portfolio_path(self.data_dir, "sk")
        path.write_text("{broken", encoding="utf-8")

        with self.assertLogs("market_digest_bot", level="WARNING"):
            self.assertIsNone(portfolio.load_portfolio(path))


if __name__ == "__main__":
    unittest.main()
