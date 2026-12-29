import re
import time

from app.utils.logger import logger


class ScreenerService:
    """
    Fallback source for quarterly financial results when NSE has no filing.

    Uses Playwright to render https://www.screener.in/company/<SYMBOL>/consolidated/
    which loads quarterly results via JS. Extracts Sales, Net Profit, etc. for the
    exact target quarter (e.g. Q4 01-Jan-2026 → 31-Mar-2026) and returns a
    financial_data dict in the same normalized crore format as NSE/XBRL.
    """

    def _quarter_label(self, from_date: str, to_date: str) -> str:
        """Map period to screener's header label like 'Mar 2026', 'Jun 2026'."""
        # Screener headers are like Mar 2026 for Q4 Jan-Mar 2026, Jun 2026 for Q1 Apr-Jun 2026
        mapping = {
            ("01-Jan-2026", "31-Mar-2026"): "Mar 2026",
            ("01-Apr-2026", "30-Jun-2026"): "Jun 2026",
            ("01-Jul-2025", "30-Sep-2025"): "Sep 2025",
            ("01-Oct-2025", "31-Dec-2025"): "Dec 2025",
            ("01-Apr-2025", "30-Jun-2025"): "Jun 2025",
            ("01-Jan-2025", "31-Mar-2025"): "Mar 2025",
        }
        return mapping.get((from_date, to_date))

    def get_quarterly_results(self, symbol: str, from_date: str, to_date: str) -> dict | None:
        """
        Fetch quarterly results for a symbol and exact period from screener.in.

        Returns financial_data dict with sales, net_profit, etc. in crores,
        or None if not found / failed. Never raises — returns None on failure
        so the caller can fall back to Not available.
        """
        label = self._quarter_label(from_date, to_date)
        # For now, only handle the known 6 quarters we care about; for others, derive from to_date
        if not label:
            try:
                from datetime import datetime
                to_dt = datetime.strptime(to_date, "%d-%b-%Y")
                month_map = {3: "Mar", 6: "Jun", 9: "Sep", 12: "Dec"}
                label = f"{month_map.get(to_dt.month, to_dt.strftime('%b'))} {to_dt.year}"
            except Exception:
                label = None

        if not label:
            logger.info(f"SCREENER SKIP | {symbol} {from_date}->{to_date} | no label mapping")
            return None

        url = f"https://www.screener.in/company/{symbol}/consolidated/"
        # Fallback to standalone if consolidated not found will be handled by Playwright (it will still load)

        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page(user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36")
                page.goto(url, wait_until="domcontentloaded", timeout=15000)
                # Wait for quarterly table to load (it has id="quarters")
                try:
                    page.wait_for_selector("#quarters table", timeout=10000)
                except Exception:
                    # Try alternative selector
                    page.wait_for_selector("text=Quarterly Results", timeout=5000)

                # Give JS a moment to render the table columns
                time.sleep(2)

                # Extract the quarterly table HTML
                html = page.content()
                browser.close()

            # Parse the quarterly table for the target label
            # The table has thead with th for each quarter, and tbody rows for Sales, Expenses, etc.
            # Use regex to find the quarterly table section
            # Find the quarters section
            q_idx = html.find("Quarterly Results")
            if q_idx == -1:
                logger.info(f"SCREENER NOT FOUND | {symbol} {label} | Quarterly Results section not found")
                return None

            # Find the table after Quarterly Results
            table_start = html.find("<table", q_idx)
            if table_start == -1:
                logger.info(f"SCREENER NOT FOUND | {symbol} {label} | table not found")
                return None
            table_end = html.find("</table>", table_start) + len("</table>")
            table_html = html[table_start:table_end]

            # Extract headers
            headers = re.findall(r'<th[^>]*>(.*?)</th>', table_html, re.S)
            clean_headers = [re.sub(r'<[^>]+>', '', h).strip() for h in headers]
            # Find column index for our label
            col_idx = None
            for idx, h in enumerate(clean_headers):
                if h == label:
                    col_idx = idx
                    break
            # Headers include an empty first th for row labels, so col_idx is 1-based in data
            # But our regex includes that empty th, so we need to adjust
            if col_idx is None:
                logger.info(f"SCREENER NOT FOUND | {symbol} {label} | header not in {clean_headers[:5]}...")
                return None

            # Extract Sales row
            # Find Sales row
            sales_match = re.search(r'<td[^>]*>\s*<button[^>]*>\s*Sales.*?</button>.*?</td>(.*?)</tr>', table_html, re.S)
            if not sales_match:
                # Alternative: find Sales without button
                sales_match = re.search(r'Sales.*?</td>(.*?)</tr>', table_html, re.S)
            if sales_match:
                sales_row = sales_match.group(1)
                # Extract td values in this row
                sales_vals = re.findall(r'<td[^>]*>(.*?)</td>', sales_row, re.S)
                clean_sales = [re.sub(r'<[^>]+>', '', v).strip().replace(',', '') for v in sales_vals]
                # The sales_vals should correspond to headers[1:] (excluding first empty)
                # So col_idx-1 in sales_vals (since headers[0] is empty)
                data_idx = col_idx - 1
                if 0 <= data_idx < len(clean_sales):
                    sales_str = clean_sales[data_idx]
                    try:
                        sales = float(sales_str) if sales_str and sales_str != '-' else None
                    except:
                        sales = None
                    if sales is not None:
                        logger.info(f"SCREENER FOUND | {symbol} {label} Sales={sales} Cr")
                        # For now, return minimal financial_data with sales
                        # Screener also has Net Profit, etc., but for QoQ we primarily need sales
                        # We can also try to extract Net Profit, EBITDA, etc. similarly
                        # For now, return sales and try to get other metrics
                        financial_data = {"sales": sales, "currency": "INR", "unit": "crore", "conversion_factor": 10000000}
                        # Try to extract Net Profit row
                        net_match = re.search(r'Net Profit.*?</td>(.*?)</tr>', table_html, re.S)
                        if net_match:
                            net_row = net_match.group(1)
                            net_vals = re.findall(r'<td[^>]*>(.*?)</td>', net_row, re.S)
                            clean_net = [re.sub(r'<[^>]+>', '', v).strip().replace(',', '') for v in net_vals]
                            if 0 <= data_idx < len(clean_net):
                                try:
                                    financial_data["net_profit"] = float(clean_net[data_idx]) if clean_net[data_idx] and clean_net[data_idx] != '-' else None
                                except:
                                    pass
                        return financial_data

            logger.info(f"SCREENER NOT FOUND | {symbol} {label} | Sales not found in row")
            return None

        except Exception as e:
            logger.warning(f"SCREENER FETCH FAILED | {symbol} {label} | {e}", exc_info=True)
            return None
