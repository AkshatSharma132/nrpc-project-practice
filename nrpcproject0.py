"""
Central configuration for the NRPC DSM pipeline.
All secrets are pulled from environment variables (.env), never hardcoded.
"""
import os
import logging      
import re
import sys
import asyncio
import datetime
import pandas as pd
from dataclasses import dataclass
from contextlib import asynccontextmanager
from playwright.async_api import Page, async_playwright
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from dotenv import load_dotenv
from urllib.parse import quote_plus

# --------------------------------------------------------------------------------------------------
#                                        CONFIG
# --------------------------------------------------------------------------------------------------
load_dotenv()

# --- Portal ---
PORTAL_URL = os.getenv(
    "PORTAL_URL",
    "https://nrpc.gov.in/DSM%20Account/DSM%20account_241"
)

# --- MySQL ---
DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = int(os.getenv("DB_PORT", "3306"))
DB_USER = os.getenv("DB_USER", "root")
DB_PASSWORD = os.getenv("DB_PASSWORD", "")
DB_NAME = os.getenv("DB_NAME", "nrpc_dsm")

# --- Behaviour toggles ---
ENABLE_PER_WEEK_TABLE = os.getenv("ENABLE_PER_WEEK_TABLE", "true").lower() == "true"
ENABLE_MASTER_TABLE = os.getenv("ENABLE_MASTER_TABLE", "true").lower() == "true"
ENABLE_PIVOTED_TABLE = os.getenv("ENABLE_PIVOTED_TABLE", "true").lower() == "true"
MASTER_TABLE_NAME = "frequency_master"

# --- Paths ---
DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "downloads")
LOG_DIR = os.getenv("LOG_DIR", "logs")

# --- Excel ---
FREQUENCY_SHEET_NAME = "Frequency"
HEADER_SKIP_ROWS = 1

# --- Email notification (Gmail SMTP)---
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
EMAIL_FROM = os.getenv("EMAIL_FROM", "")
EMAIL_APP_PASSWORD = os.getenv("EMAIL_APP_PASSWORD", "")
EMAIL_TO = os.getenv("EMAIL_TO", "")

# -------------------------------------------------------------------------------------------------
#                                     BROWSER
# -------------------------------------------------------------------------------------------------

logger = logging.getLogger(__name__)        #This helps identify which module produced the log.

@asynccontextmanager
async def get_browser_page(headless: bool = True):
    """
    A context (browser.new_context()) is like opening a separate, 
    disposable browser profile inside that same running browser — 
    its own cookies, its own local storage, its own cache, its own downloads folder — 
    completely isolated from any other context, even though they're all sharing the same 
    underlying browser process.
    """
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=headless)
        context = await browser.new_context(accept_downloads=True)
        page = await context.new_page()
        try:
            logger.info("Browser launched.")
            yield page
        finally:
            await context.close()
            await browser.close()
            logger.info("Browser closed.")
# --------------------------------------------------------------------------------------------------------------------
#                                                DOWNLOADER
# --------------------------------------------------------------------------------------------------------------------

logger = logging.getLogger(__name__) 

@dataclass      #creates the constructor (a container object) of billing_range, week_label, filepath to self. 
class WeekFileInfo:
    billing_range: str  
    week_label: str
    filepath: str  

def _parse_billing_end_date(billing_range: str) -> datetime.date:
    """
    Parses a "DDMMYY-DDMMYY" billing range and returns the END date,
    used to determine which period is chronologically latest.
    Input = 150626-210626
    Goal = 21 June 2026 as that is the date we will compare.
    This comparison works perfectly.
    """
    _, end_str = billing_range.split("-")
    return datetime.datetime.strptime(end_str.strip(), "%d%m%y").date()
    
async def find_latest_original_row(page: Page) -> WeekFileInfo:
    """
    Goes to the portal, grabs the first data row's Billing / Week columns
    for naming, clicks the "Supporting File" link in that same row, and
    saves the download locally.
    """
    logger.info("Navigating to portal: %s", PORTAL_URL)
    await page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout= 60000)

    rows = page.locator("table tbody tr")
    await rows.first.wait_for(state = "visible", timeout=30000) 
    row_count = await rows.count()
    if row_count == 0:
        raise RuntimeError("No rows found in the DSM table.")
    
    parsed_rows = []  # It stores all parsed rows. List of (row_index, billing_range, week_label, end_date).
    for i in range(row_count):
        cells = rows.nth(i).locator("td")       
        billing = (await cells.nth(1).inner_text()).strip() 
        week_label = (await cells.nth(2).inner_text()).strip()
        try:
            end_date = _parse_billing_end_date(billing) 
        except ValueError:
            logger.warning("Could not parse billing range '%s' on row %d — skipping.", billing, i)
            continue
        parsed_rows.append((i, billing, week_label, end_date))
        
    if not parsed_rows:
        raise RuntimeError("No rows with a parseable billing range were found.")
 
    latest_end_date = max(r[3] for r in parsed_rows)  
    target_billing = next(r[1] for r in parsed_rows if r[3] == latest_end_date)
    logger.info(
        "Chronologically latest billing range: %s (end date %s)",
        target_billing, latest_end_date,
    )

    candidates = [(i, wl) for (i, billing, wl, _) in parsed_rows if billing == target_billing]
 
    # Pivot : prefer the row WITHOUT an "_R<n>" suffix (the original)
    chosen_index = None
    chosen_week_label = None
    for i, week_label in candidates:
        if not re.search(r"_R\d+", week_label): 
            chosen_index = i
            chosen_week_label = week_label
            break
 
    if chosen_index is None:
        candidates.sort(key=lambda c: int(re.search(r"_R(\d+)", c[1]).group(1)))
        chosen_index, chosen_week_label = candidates[0]
        logger.warning(
            "No original (non-revised) row found for billing %s — "
            "falling back to revised row: %s", target_billing, chosen_week_label
        )
    
    logger.info("Selected row -> Billing: %s | Week: %s", target_billing, chosen_week_label)
    return chosen_index, target_billing, chosen_week_label

async def download_latest_supporting_file(page: Page) -> WeekFileInfo:
    """
    Finds the chronologically latest ORIGINAL row (via find_latest_original_row)
    and sownloads its supporting file.
    """
    chosen_index, target_billing, chosen_week_label = await find_latest_original_row(page)

    rows = page.locator("table tbody tr")
    chosen_row = rows.nth(chosen_index)
    supporting_file_link = chosen_row.locator("td").nth(4).locator("a")
 
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
 
    async with page.expect_download(timeout=30000) as download_info:
        await supporting_file_link.click()  
    download = await download_info.value    
 
    safe_name = target_billing.replace("/", "-")
    filepath = os.path.join(DOWNLOAD_DIR, f"{safe_name}.xlsx")
    await download.save_as(filepath)       
 
    logger.info("Downloaded supporting file to: %s", filepath)
 
    return WeekFileInfo(
        billing_range=target_billing,
        week_label=chosen_week_label,
        filepath=filepath,
    )

# -------------------------------------------------------------------------------------------------------
#                                       EXCEL READER
# -------------------------------------------------------------------------------------------------------
"""
Reads the downloaded Excel file and extracts the "Frequency" sheet
into a clean pandas DataFrame with columns: Frequency_Date, F1..F96.
"""

logger = logging.getLogger(__name__)


def read_frequency_sheet(filepath: str) -> pd.DataFrame:
    """
    Opens the given .xlsx file, reads the "Frequency" sheet, skips the
    title banner row, and returns a DataFrame with a proper Frequency_Date
    column (as date) and F1..F96 numeric columns.
    """
    logger.info("Reading sheet '%s' from %s", FREQUENCY_SHEET_NAME, filepath)

    df = pd.read_excel( 
        filepath,       
        sheet_name=FREQUENCY_SHEET_NAME,
        skiprows=HEADER_SKIP_ROWS,
    )

    df = df.dropna(axis=1, how="all")       
    df = df.dropna(how="all")               

    df.columns = [str(c).strip() for c in df.columns]
    if "Frequency_Date" not in df.columns:
        raise ValueError(
            f"Expected 'Frequency_Date' column not found. Got: {list(df.columns)}"
        )

    df["Frequency_Date"] = pd.to_datetime(df["Frequency_Date"], dayfirst=True).dt.date      

    f_cols = [c for c in df.columns if c != "Frequency_Date"]
    for col in f_cols:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    logger.info("Parsed %d rows, %d F-columns", len(df), len(f_cols))
    return df

# -------------------------------------------------------------------------------------------------------
#                                     CONNECTION
# ------------------------------------------------------------------------------------------------------
"""
MySQL connection via SQLAlchemy (Everything that wants to talk to MySQL uses this Engine). Creates the database if it doesn't
already exist, then returns an Engine scoped to it.
"""

logger = logging.getLogger(__name__)    

def get_engine() -> Engine:             
    encoded_password = quote_plus(DB_PASSWORD) 
    print(f"DEBUG -> USER={DB_USER!r} HOST={DB_HOST!r} PORT={DB_PORT!r} PASS_LEN={len(DB_PASSWORD)} PASS_REPR={DB_PASSWORD!r}")
    """
    Returns a SQLAlchemy engine connected to DB_NAME, creating the
    database first if needed (relevant for the very first run).
    """
    server_url = f"mysql+pymysql://{DB_USER}:{encoded_password}@{DB_HOST}:{DB_PORT}/"
    server_engine = create_engine(server_url)

    with server_engine.connect() as conn:
        conn.execute(text(
            f"CREATE DATABASE IF NOT EXISTS `{DB_NAME}` "
            f"CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
        ))
        conn.commit()

    db_url = f"mysql+pymysql://{DB_USER}:{encoded_password}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    logger.info("Connected to database '%s' at %s:%s", DB_NAME, DB_HOST, DB_PORT)
    return create_engine(db_url)


# ------------------------------------------------------------------------------------------------
#                                          PER WEEK LOADER
# ------------------------------------------------------------------------------------------------
"""
Loads a week's Frequency data into its OWN table, e.g. `frequency_150626_210626`.

If the pipeline is re-run for the same week, the table is dropped and
recreated so the latest data always wins (per the "accept latest" rule).
"""

logger = logging.getLogger(__name__)        


def _table_name_from_billing(billing_range: str) -> str:
    """
    Converts a billing range like "150626-210626" into a safe SQL
    table name: "frequency_150626_210626".
    """
    safe = re.sub(r"[^0-9A-Za-z]", "_", billing_range)
    return f"frequency_{safe}"

def load_per_week_table(engine: Engine, df: pd.DataFrame, billing_range: str) -> str:
    """
    Drops (if exists) and recreates a table named after the billing range,
    then inserts all rows from df. Returns the table name used.
    """
    table_name = _table_name_from_billing(billing_range)

    with engine.connect() as conn:  
        conn.execute(text(f"DROP TABLE IF EXISTS `{table_name}`"))
        conn.commit()

    df.to_sql(table_name, con=engine, if_exists="replace", index=False)

    with engine.connect() as conn:
        conn.execute(text(
            f"ALTER TABLE `{table_name}` "
            f"ADD PRIMARY KEY (`Frequency_Date`)"
        ))
        conn.commit()

    logger.info("Per-week table '%s' loaded with %d rows.", table_name, len(df))
    return table_name

# -----------------------------------------------------------------------------------------------
#                              PIVOTED (TRANSPOSED) WIDE TABLE
# -----------------------------------------------------------------------------------------------
"""
Transposes the wide weekly data so each row = one interval (F1..F96) and
each column = one date within that week — matching the spreadsheet-style
pivot view (rows/columns swapped from the raw F1..F96-as-columns layout).

Saved as a fresh per-week table each run (dropped & recreated), since the
date columns change every week — same pattern as load_per_week_table.
"""

logger = logging.getLogger(__name__)        


def build_pivoted_wide(df: pd.DataFrame) -> pd.DataFrame:
    f_columns = [c for c in df.columns if c != "Frequency_Date"]
    transposed = df.set_index("Frequency_Date")[f_columns].T
    transposed.index.name = "Interval_Label"
    transposed = transposed.reset_index()

    new_col_names = ["Interval_Label"] + [d.strftime("%d-%m-%Y") for d in df["Frequency_Date"]]
    transposed.columns = new_col_names
    return transposed


def _pivoted_table_name(billing_range: str) -> str:
    """Converts a billing range into a safe pivoted-table name."""
    safe = re.sub(r"[^0-9A-Za-z]", "_", billing_range)
    return f"frequency_pivoted_{safe}"


def load_pivoted_table(engine: Engine, df: pd.DataFrame, billing_range: str) -> str:
    """
    Creates a fresh per-week pivoted table (rows=intervals, columns=dates).
    Dropped and recreated on every run so a rerun always reflects the
    latest data for that week. Returns the table name used.
    """
    table_name = _pivoted_table_name(billing_range)
    pivoted = build_pivoted_wide(df)

    with engine.connect() as conn:
        conn.execute(text(f"DROP TABLE IF EXISTS `{table_name}`"))
        conn.commit()

    pivoted.to_sql(table_name, con=engine, if_exists="replace", index=False)

    logger.info("Pivoted table '%s' created with %d interval rows.", table_name, len(pivoted))
    return table_name

# -----------------------------------------------------------------------------------------------
#                                         MASTER LOADER
# -----------------------------------------------------------------------------------------------
"""
Loads a week's Frequency data into the single running `frequency_master`
table, tagging each row with its week_range/week_label/loaded_at.

Uses INSERT ... ON DUPLICATE KEY UPDATE keyed on (week_range, Frequency_Date)
so that if the same week is processed twice, the newest data overwrites
the old row rather than creating a duplicate.
"""

logger = logging.getLogger(__name__)


def _ensure_master_table(engine: Engine, f_columns: list[str]) -> None:
    """Creates frequency_master if it doesn't already exist."""
    f_cols_sql = ",\n".join(f"`{c}` DECIMAL(6,2)" for c in f_columns)
    create_sql = f"""
    CREATE TABLE IF NOT EXISTS `{MASTER_TABLE_NAME}` (
        `week_range` VARCHAR(20) NOT NULL,
        `week_label` VARCHAR(30) NOT NULL, 
        `Frequency_Date` DATE NOT NULL,
        {f_cols_sql},
        `loaded_at` DATETIME NOT NULL,
        PRIMARY KEY (`week_range`, `week_label`, `Frequency_Date`) 
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
    """
    with engine.connect() as conn:
        conn.execute(text(create_sql))
        conn.commit()


def load_master_table(
    engine: Engine,
    df: pd.DataFrame,
    billing_range: str,
    week_label: str,
) -> int:
    """
    Upserts all rows of df into frequency_master, tagged with the given
    billing_range/week_label. Returns the number of rows processed.
    """
    f_columns = [c for c in df.columns if c != "Frequency_Date"]
    _ensure_master_table(engine, f_columns)

    now = datetime.datetime.now()
    all_cols = ["week_range", "week_label", "Frequency_Date"] + f_columns + ["loaded_at"]
    col_list_sql = ", ".join(f"`{c}`" for c in all_cols)
    placeholders = ", ".join(f":{c}" for c in all_cols)
    update_clause = ", ".join(f"`{c}` = VALUES(`{c}`)" for c in f_columns + ["loaded_at"])

    upsert_sql = text(f"""
        INSERT INTO `{MASTER_TABLE_NAME}` ({col_list_sql})
        VALUES ({placeholders})
        ON DUPLICATE KEY UPDATE {update_clause}     #if row already exists, replace these columns.
    """)

    rows = []
    for _, row in df.iterrows():
        record = {
            "week_range": billing_range,
            "week_label": week_label,
            "Frequency_Date": row["Frequency_Date"],
            "loaded_at": now,
        }
        for c in f_columns:
            record[c] = row[c]
        rows.append(record)

    with engine.connect() as conn:
        conn.execute(upsert_sql, rows)
        conn.commit()

    logger.info(
        "Master table '%s' upserted %d rows for week %s.",
        MASTER_TABLE_NAME, len(rows), billing_range,
    )
    return len(rows)

# ----------------------------------------------------------------------------------------------
#                                      CHECK UPDATES
# ----------------------------------------------------------------------------------------------

"""
Lightweight checkup for new NRPC DSM data.

Designed to be scheduled to run every day(eg. via Windows Task Scheduler or cron). 
The script itself decides whether to actually do something.

    - On Monday–Friday: exits immediately, does nothing.
    - On Saturday/Sunday: scans the NRPC portal for the latest ORIGINAL
      billing period. If it's NOT already in frequency_master, sends you
      an email notification so you know it's time to run the full pipeline
      (main.py) to extract it.

So we schedule this seperately from main.py:
 - main.py          -> run weekly(actual extraction)
 - check_updates    -> run daily(this file = just checks + notifies)
"""
"""
Monday      0
Tuesday     1
Wednesday   2
Thursday    3
Friday      4
Saturday    5
Sunday      6
"""
SCAN_WEEKDAYS = {0,1,2,3,4,5,6}

def setup_logging_check() -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    logging.basicConfig(
        level= logging.INFO,
        format = "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        handlers=[
            logging.FileHandler(os.path.join(LOG_DIR, "check_updates.log")),
            logging.StreamHandler(sys.stdout),
            ],
        )

async def run_check() ->None:
    logger = logging.getLogger("check_updates")

    today = datetime.date.today()
    if today.weekday() not in SCAN_WEEKDAYS:
        logger.info("Today is %s — not a scan day, skipping.", today.strftime("%A"))
        return
 
    logger.info("Today is %s — scanning NRPC portal for updates.", today.strftime("%A"))
 
    async with get_browser_page(headless=True) as page:
        _, billing_range, week_label = await find_latest_original_row(page)
 
    engine = get_engine()   
 
    if billing_exists(engine, billing_range):
        logger.info("No new data — billing %s is already in the database.", billing_range)
        return
 
    logger.info("NEW data found: billing %s (%s) — sending notification.", billing_range, week_label)
    send_email(
        subject=f"NRPC DSM: New data available ({billing_range})",
        body=(
            f"New frequency data is available on the NRPC portal.\n\n"
            f"Billing range: {billing_range}\n"
            f"Week label: {week_label}\n\n"
            f"Run the pipeline (main.py) to extract and load it."
        ),
    )
 
 
def main_check() -> None:
    setup_logging_check()
    logger = logging.getLogger("check_updates")
    try:
        asyncio.run(run_check())
    except Exception:
        logger.exception("Check run FAILED")
        sys.exit(1)


# ----------------------------------------------------------------------------------------------
#                                      CHECKER
# ----------------------------------------------------------------------------------------------

def billing_exists(engine:Engine, billing_range: str, week_label:str) ->bool:
    """
    Returns True if frequency_master already has at least one row for
    this billing_range, False otherwise (including if the table doesn't
    exist yet — e.g. before the very first successful pipeline run).
    """
    check_sql = text(f"""
            SELECT 1 FROM `{MASTER_TABLE_NAME}`
            WHERE `week_range` = :billing_range
            AND `week_label` =:week_label
            LIMIT 1            
                """)
    
    try:
        with engine.connect() as conn:
            result = conn.execute(check_sql, {"billing_range": billing_range, "week_label":week_label})
            return result.first() is not None
    except Exception:
        logger.warning(
            "Could not check frequency_master as it may not exists yet - "
            "treating billing %s as new.", billing_range
        )        
        return False
    
# ----------------------------------------------------------------------------------------------
#                                     EMAIL NOTIFIER
# ----------------------------------------------------------------------------------------------
"""
Sends email notifications via Gmail SMTP using Python's built-in smtplib
(no extra package installs needed).
 
Gmail requires an "App Password" rather than your normal account password
for this kind of script login. See README.md for how to generate one.
"""
import logging
import smtplib
from email.mime.text import MIMEText
 
logger = logging.getLogger(__name__)        

def send_email(subject: str, body: str) -> None:
    """
    Sends a plain-text email from EMAIL_FROM to EMAIL_TO via Gmail SMTP.
    Raises an exception if credentials are missing or the send fails —
    the caller should decide whether that's fatal or just worth logging.
    """
    if not EMAIL_FROM or not EMAIL_APP_PASSWORD or not EMAIL_TO:
        raise RuntimeError(
            "Email is not configured — set EMAIL_FROM, EMAIL_APP_PASSWORD, "
            "and EMAIL_TO in your .env file."
        )
    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = EMAIL_FROM
    msg["To"] = EMAIL_TO

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()  
        server.login(EMAIL_FROM, EMAIL_APP_PASSWORD)
        server.sendmail(EMAIL_FROM, [EMAIL_TO], msg.as_string())

    logger.info("Notification email sent to %s (subject: %s): ",EMAIL_TO, subject)


# ----------------------------------------------------------------------------------------------
#                                      MAIN
# ----------------------------------------------------------------------------------------------

def setup_logging_pipeline() -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        handlers=[
            logging.FileHandler(os.path.join(LOG_DIR, "pipeline.log")),
            logging.StreamHandler(sys.stdout),
        ],
    )

async def run_pipeline() -> None:
    logger = logging.getLogger("pipeline")
    logger.info("=== NRPC DSM pipeline run started ===")

    async with get_browser_page(headless=True) as page:
        week_file = await download_latest_supporting_file(page)

    df = read_frequency_sheet(week_file.filepath)

    engine = get_engine()

    if ENABLE_PER_WEEK_TABLE:
        table_name = load_per_week_table(engine, df, week_file.billing_range)
        logger.info("Per-week table ready: %s", table_name)

    if ENABLE_PIVOTED_TABLE:
        pivoted_table_name = load_pivoted_table(engine, df, week_file.billing_range)
        logger.info("Pivoted table ready: %s", pivoted_table_name)

    if ENABLE_MASTER_TABLE:
        row_count = load_master_table(
            engine, df, week_file.billing_range, week_file.week_label
        )
        logger.info("Master table updated: %d rows for week %s", row_count, week_file.billing_range)
    logger.info("=== NRPC DSM pipeline run started ===")

def main_pipeline() -> None:
    setup_logging_pipeline()
    logger = logging.getLogger("pipeline")
    try:
        asyncio.run(run_pipeline())
    except Exception:
        logger.exception("Pipeline run FAILED")
        sys.exit(1)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1].lower() == "check":
        main_check()
    else:
        main_pipeline()
