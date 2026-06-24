# /// script
# dependencies = [
#   "google-genai",
#   "pandas",
#   "openpyxl",
#   "pydantic",
#   "python-dotenv",
# ]
# ///

import os
import time
import json
import argparse
import pandas as pd
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from dotenv import load_dotenv

# 1. Advanced Output Schema matching the 6 specific insights + Syariah label
class Insight(BaseModel):
    ticker: str = Field(description="The stock ticker code (e.g., ADRO, GOTO)")
    is_syariah: bool = Field(description="True if the stock is officially recognized as a Syariah/Sharia-compliant stock in Indonesia (e.g., in ISSI/JII), otherwise False.")
    category: str = Field(description="Must be one of: 'Strategic Foreign Hold', 'Hot Money Target', 'Smart Money Favorite', 'Retail Casino', 'Low Float Risk', or 'Corporate Treasury Spike'")
    analysis: str = Field(description="Factual summary explaining why the stock fits this category based on its specific ownership percentages.")

class BatchAnalysis(BaseModel):
    insights: list[Insight]

def load_clean_and_enrich_ksei(file_path):
    """Reads raw KSEI text file, cleans schema, and calculates advanced analytical ratios."""
    print(f"Reading and enriching {file_path}...")
    df = pd.read_csv(file_path, sep="|", encoding="utf-8")

    # Clean Column Names
    new_cols = list(df.columns)
    total_count = 0
    for i, col in enumerate(new_cols):
        c_clean = col.strip()
        if "Total" in c_clean:
            total_count += 1
            new_cols[i] = "Local_Total" if total_count == 1 else "Foreign_Total"
        else:
            new_cols[i] = c_clean.replace(" ", "_").replace(".", "")
    df.columns = new_cols

    # Filter for Equities early to save memory
    df = df[df['Type'].str.strip() == 'EQUITY'].copy()
    df['Code'] = df['Code'].str.strip()

    # Convert numeric columns safely
    numeric_cols = ['Local_IS', 'Local_CP', 'Local_PF', 'Local_IB', 'Local_ID', 'Local_MF',
                    'Foreign_IS', 'Foreign_CP', 'Foreign_PF', 'Foreign_IB', 'Foreign_ID', 'Foreign_MF',
                    'Local_Total', 'Foreign_Total']
    for col in numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors='coerce').fillna(0)

    # --- ADVANCED FEATURE ENGINEERING (The Math) ---
    df['Total_Shares'] = df['Local_Total'] + df['Foreign_Total']

    # Prevent division by zero
    safe_total = df['Total_Shares'].replace(0, 1)

    # 1. Retail Speculation (Retail Ratio)
    df['Pct_Retail'] = round(((df['Local_ID'] + df['Foreign_ID']) / safe_total) * 100, 2)

    # 2. Smart Money (Local Pension + Insurance)
    df['Pct_Smart_Money'] = round(((df['Local_PF'] + df['Local_IS']) / safe_total) * 100, 2)

    # 3. Hot Money (Foreign Portfolios, Mutual Funds, Investment Banks)
    df['Pct_Hot_Money'] = round(((df['Foreign_PF'] + df['Foreign_MF'] + df['Foreign_IB']) / safe_total) * 100, 2)

    # 4. Strategic Foreign (Foreign Corporate Control)
    df['Pct_Strategic_Foreign'] = round((df['Foreign_CP'] / safe_total) * 100, 2)

    # 5. Corporate Treasury / Cross-Holding (Local Corporate)
    df['Pct_Corp_Treasury'] = round((df['Local_CP'] / safe_total) * 100, 2)

    # 6. True Free Float estimation (Total minus Corporate holdings)
    df['Pct_Free_Float'] = round(((df['Total_Shares'] - df['Local_CP'] - df['Foreign_CP']) / safe_total) * 100, 2)

    # Keep only the essential columns for the AI to reduce token usage and improve focus
    ai_columns = [
        'Code', 'Price', 'Pct_Retail', 'Pct_Smart_Money', 'Pct_Hot_Money',
        'Pct_Strategic_Foreign', 'Pct_Corp_Treasury', 'Pct_Free_Float'
    ]
    return df[ai_columns]

def analyze_batch_with_gemini(client, batch_df, batch_number, specific_mode=False):
    """Sends enriched KSEI ratios into the automated AI routing framework."""
    data_payload = batch_df.to_dict(orient="records")

    instruction = (
        "Provide an insight row for EVERY SINGLE ticker in the payload. Do not skip any stocks."
        if specific_mode else
        "Extract ONLY the stocks that show extreme or highly notable percentage concentrations in one of the 6 core categories."
    )

    prompt = f"""
    You are an elite institutional quantitative analyst.
    I have pre-calculated the core ownership percentages for Indonesian stocks based on KSEI registry data.

    Categories Explained:
    - Pct_Retail: High means speculative, retail-driven (Local ID + Foreign ID).
    - Pct_Smart_Money: High means safe haven, backed by Pension/Insurance (Local PF + IS).
    - Pct_Hot_Money: High means vulnerable to global macro shifts (Foreign PF + MF + IB).
    - Pct_Strategic_Foreign: High means FDI or foreign parent control (Foreign CP).
    - Pct_Corp_Treasury: High means cross-ownership by local conglomerates (Local CP).
    - Pct_Free_Float: Low means the stock is illiquid and easily cornered.

    Task: {instruction}
    Read the percentages, categorize the stock, provide the Syariah compliance status, and write a 1-2 sentence professional justification.

    Input Dataset:
    {json.dumps(data_payload, default=str)}
    """

    model_tier_list = [
        "gemini-3.1-flash-lite",
        "gemini-2.5-flash",
        "gemini-2.0-flash",
        "gemma-4-31b-it",
        "gemini-1.5-flash"
    ]

    for model_name in model_tier_list:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.1,
                    response_mime_type="application/json",
                    response_schema=BatchAnalysis,
                )
            )

            parsed_data = response.parsed
            if parsed_data and hasattr(parsed_data, 'insights'):
                return [insight.model_dump() for insight in parsed_data.insights]
            return []

        except Exception as e:
            err_msg = str(e).lower()
            if any(kwd in err_msg for kwd in ["503", "500", "unavailable", "demand", "not found", "404", "400", "429", "invalid"]):
                print(f"⚠️ [{model_name}] busy/unavailable ({err_msg[:40]}...). Rotating downstream...")
                time.sleep(1.5)
                continue
            else:
                print(f"❌ Error on {model_name}: {e}")
                return []

    print(f"🚨 All fallback models exhausted for Batch {batch_number}.")
    return []

def main():
    load_dotenv()

    parser = argparse.ArgumentParser(description="Advanced KSEI Quantitative Analyzer")
    parser.add_argument("-i", "--input", required=True, help="Input raw .txt layout path")
    parser.add_argument("-o", "--output", default="KSEI_Advanced_Insights.xlsx", help="Spreadsheet save target destination path")
    parser.add_argument("-b", "--batch-size", type=int, default=200, help="Window constraints segmentation size")
    parser.add_argument("-t", "--tickers", default=None, help="Comma-separated ticker list")
    parser.add_argument("-a", "--all", action="store_true", help="Force extraction of insights for ALL stocks in the dataset (bypasses anomaly filtering).")

    args = parser.parse_args()

    output_filename = args.output
    if output_filename.endswith(".xlxs"):
        output_filename = output_filename.replace(".xlxs", ".xlsx")

    if "GEMINI_API_KEY" not in os.environ:
        print("Error: GEMINI_API_KEY is missing from environment.")
        return

    client = genai.Client()

    # Load and calculate math
    df_equity = load_clean_and_enrich_ksei(args.input)

    # Determine the specific extraction mode
    # If the user provides --all OR provides --tickers, we force the AI to return data for every single row fed to it.
    specific_ticker_mode = args.all

    if args.tickers:
        specific_ticker_mode = True
        target_tickers = [t.strip().upper() for t in args.tickers.split(",")]
        df_equity = df_equity[df_equity['Code'].isin(target_tickers)]
        print(f"Filtering dataset down to target symbols: {', '.join(target_tickers)}")

    total_rows = len(df_equity)
    if total_rows == 0:
        print("❌ Search returned 0 rows matching. Please verify equity names match ticker conventions.")
        return

    mode_text = "EXHAUSTIVE (All stocks)" if specific_ticker_mode else "SELECTIVE (Anomalies only)"
    print(f"Found {total_rows} matching Equity rows. Extraction Mode: {mode_text}. Analyzing in batches of {args.batch_size}...")

    all_insights = []
    batch_count = 1

    for start_idx in range(0, total_rows, args.batch_size):
        end_idx = min(start_idx + args.batch_size, total_rows)
        batch_df = df_equity.iloc[start_idx:end_idx]

        print(f"--> Sending Batch {batch_count} ({len(batch_df)} rows)...")
        batch_insights = analyze_batch_with_gemini(client, batch_df, batch_count, specific_mode=specific_ticker_mode)
        all_insights.extend(batch_insights)

        print(f"✓ Batch {batch_count} processed. Extracted {len(batch_insights)} insights.")
        batch_count += 1
        time.sleep(2)

    if all_insights:
        result_df = pd.DataFrame(all_insights)

        # Merge the AI insights with the exact calculated percentages
        final_df = pd.merge(result_df, df_equity, left_on="ticker", right_on="Code", how="left")
        final_df.drop(columns=['Code'], inplace=True)

        # Format the Syariah column for Excel readability
        final_df['is_syariah'] = final_df['is_syariah'].apply(lambda x: 'Yes' if x else 'No')

        final_df.rename(columns={
            "ticker": "Stock Ticker",
            "is_syariah": "Syariah Compliant (AI Inferred)",
            "category": "Insight Category",
            "analysis": "AI Detailed Analysis"
        }, inplace=True)

        # Reorder columns for readability
        cols = ["Stock Ticker", "Syariah Compliant (AI Inferred)", "Insight Category", "AI Detailed Analysis", "Price",
                "Pct_Retail", "Pct_Smart_Money", "Pct_Hot_Money",
                "Pct_Strategic_Foreign", "Pct_Corp_Treasury", "Pct_Free_Float"]
        final_df = final_df[cols]

        final_df.to_excel(output_filename, index=False, engine='openpyxl')
        print(f"\n🎉 Complete! Advanced Quantitative Excel saved at: {output_filename}")
    else:
        print("\nFailed to extract items. Review underlying prompt mappings or input logs.")

if __name__ == "__main__":
    main()
