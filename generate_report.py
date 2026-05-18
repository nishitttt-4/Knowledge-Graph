"""
Generate a comprehensive HTML financial report from the SEC EDGAR Knowledge Graph.

Usage:
    source .venv/bin/activate
    python generate_report.py
"""

import html
import os
from datetime import datetime

from dotenv import load_dotenv
from neo4j import GraphDatabase
from openai import OpenAI

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

NEO4J_URI = os.getenv("NEO4J_URI")
NEO4J_USERNAME = os.getenv("NEO4J_USERNAME")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD")
NEO4J_DATABASE = os.getenv("NEO4J_DATABASE") or "neo4j"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))
client = OpenAI(api_key=OPENAI_API_KEY)

COMPANY_COLORS = ["#1a5276", "#7d3c98", "#1e8449", "#c0392b", "#d4ac0d"]

REPORT_SECTIONS = {
    "item1": "Business Overview",
    "item1a": "Risk Factors",
    "item1c": "Cybersecurity",
    "item7": "Financial Analysis (MD&A)",
    "item8": "Financial Statements",
    "item10": "Directors & Corporate Governance",
    "item11": "Executive Compensation",
}


# ============================================================
# CYPHER QUERIES
# ============================================================

def query_companies():
    with driver.session(database=NEO4J_DATABASE) as session:
        results = session.run(
            """
            MATCH (c:Company)
            OPTIONAL MATCH (c)-[:FILED]->(f:Form)
            RETURN c.cusip6 AS cusip6,
                   c.names AS names,
                   c.name AS name,
                   collect({formId: f.formId, fiscalYear: f.fiscalYear,
                            filingDate: f.filingDate, summary: f.summary}) AS forms
            ORDER BY c.names[0]
            """
        )
        return [dict(r) for r in results]


def query_sections(cusip6):
    with driver.session(database=NEO4J_DATABASE) as session:
        results = session.run(
            """
            MATCH (c:Company {cusip6: $cusip6})-[:FILED]->(f:Form)-[:HAS_SECTION]->(s:Section)
            RETURN s.item AS item, s.title AS title, s.summary AS summary,
                   f.fiscalYear AS fiscalYear
            ORDER BY f.fiscalYear DESC, s.item
            """,
            cusip6=cusip6,
        )
        return [dict(r) for r in results]


def query_risk_subsections(cusip6):
    with driver.session(database=NEO4J_DATABASE) as session:
        results = session.run(
            """
            MATCH (c:Company {cusip6: $cusip6})-[:FILED]->(f:Form)
                  -[:HAS_SECTION]->(s:Section {item: 'item1a'})
                  -[:HAS_SUBSECTION]->(ss:SubSection)
            WHERE ss.summary IS NOT NULL AND ss.title <> '_intro'
            RETURN ss.title AS title, ss.summary AS summary
            LIMIT 5
            """,
            cusip6=cusip6,
        )
        return [dict(r) for r in results]


def query_holdings(cusip6):
    with driver.session(database=NEO4J_DATABASE) as session:
        results = session.run(
            """
            MATCH (mgr:Manager)-[owns:OWNS_STOCK_IN]->(c:Company {cusip6: $cusip6})
            RETURN mgr.name AS manager, owns.value AS value,
                   owns.shares AS shares, owns.reportCalendarOrQuarter AS quarter
            ORDER BY owns.value DESC
            LIMIT 15
            """,
            cusip6=cusip6,
        )
        return [dict(r) for r in results]


def query_articles(cusip6):
    with driver.session(database=NEO4J_DATABASE) as session:
        results = session.run(
            """
            MATCH (c:Company {cusip6: $cusip6})-[:HAS_ARTICLE]->(a:Article)
            RETURN a.title AS title, a.source AS source, a.date AS date, a.link AS link
            ORDER BY a.date DESC
            LIMIT 20
            """,
            cusip6=cusip6,
        )
        return [dict(r) for r in results]


def query_graph_stats():
    with driver.session(database=NEO4J_DATABASE) as session:
        nodes = session.run(
            "MATCH (n) RETURN labels(n)[0] AS label, count(n) AS count ORDER BY count DESC"
        )
        node_stats = [dict(r) for r in nodes]

        rels = session.run(
            "MATCH ()-[r]->() RETURN type(r) AS type, count(r) AS count ORDER BY count DESC"
        )
        rel_stats = [dict(r) for r in rels]

    return node_stats, rel_stats


# ============================================================
# LLM CALLS
# ============================================================

def generate_executive_summary(companies):
    summaries = []
    for c in companies:
        name = (c["names"] or [c["name"] or "Unknown"])[0]
        for f in c["forms"]:
            if f.get("summary"):
                summaries.append(f"**{name}** (FY{f['fiscalYear']}):\n{f['summary']}")

    if not summaries:
        return "No filing summaries available to generate an executive summary."

    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": "You are a senior financial analyst writing a professional report. Write in clear, concise paragraphs."},
                {"role": "user", "content": (
                    "Write a 3-4 paragraph executive summary covering the following companies "
                    "based on their 10-K filing summaries. Focus on business overview, financial "
                    "health, and strategic positioning.\n\n" + "\n\n".join(summaries)
                )},
            ],
        )
        return response.choices[0].message.content
    except Exception as e:
        print(f"  Warning: LLM call failed: {e}")
        return "Executive summary unavailable (LLM error)."


def generate_comparative_analysis(companies):
    section_text = []
    for c in companies:
        name = (c["names"] or [c["name"] or "Unknown"])[0]
        for s in c.get("sections", []):
            if s.get("summary") and s["item"] in REPORT_SECTIONS:
                section_text.append(f"**{name} — {s['title']}**:\n{s['summary']}")

    if not section_text:
        return "No section summaries available for comparative analysis."

    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": "You are a senior financial analyst writing a professional comparative analysis."},
                {"role": "user", "content": (
                    "Compare and contrast the following companies based on their 10-K section summaries. "
                    "Cover: business models, risk profiles, financial performance, and strategic outlook. "
                    "Write 3-4 paragraphs.\n\n" + "\n\n".join(section_text)
                )},
            ],
        )
        return response.choices[0].message.content
    except Exception as e:
        print(f"  Warning: LLM call failed: {e}")
        return "Comparative analysis unavailable (LLM error)."


# ============================================================
# HTML RENDERING
# ============================================================

def esc(text):
    """HTML-escape text and convert newlines to <br>."""
    if not text:
        return ""
    return html.escape(str(text)).replace("\n", "<br>")


def fmt_currency(value):
    if value is None:
        return "N/A"
    try:
        return f"${float(value):,.0f}"
    except (ValueError, TypeError):
        return str(value)


def fmt_shares(shares):
    if shares is None:
        return "N/A"
    try:
        return f"{int(shares):,}"
    except (ValueError, TypeError):
        return str(shares)


def render_section_card(title, content, icon=""):
    if not content or content.strip() == "":
        content = "No data available for this section."
    return f"""
    <div class="section-card">
      <h3>{icon} {esc(title)}</h3>
      <p>{esc(content)}</p>
    </div>
    """


def render_report(companies, exec_summary, comparative, node_stats, rel_stats):
    now = datetime.now().strftime("%B %d, %Y at %I:%M %p")

    # Per-company HTML
    company_sections = []
    for idx, c in enumerate(companies):
        name = (c["names"] or [c["name"] or "Unknown"])[0]
        color = COMPANY_COLORS[idx % len(COMPANY_COLORS)]
        sections_by_item = {}
        for s in c.get("sections", []):
            sections_by_item[s["item"]] = s

        # Filing info
        filing_info = ""
        for f in c["forms"]:
            if f.get("formId"):
                filing_info += f"<span class='meta'>FY{f.get('fiscalYear', '?')} | Filed: {f.get('filingDate', 'N/A')}</span><br>"

        # Business overview
        item1 = sections_by_item.get("item1", {})
        business_html = render_section_card("Business Overview", item1.get("summary"))

        # Risk factors + subsections
        item1a = sections_by_item.get("item1a", {})
        risk_content = item1a.get("summary", "") or ""
        risk_subs = c.get("risk_subsections", [])
        risk_bullets = ""
        if risk_subs:
            risk_bullets = "<h4>Key Risk Areas:</h4><ul>"
            for rs in risk_subs:
                risk_bullets += f"<li><strong>{esc(rs['title'])}</strong>: {esc(rs['summary'])}</li>"
            risk_bullets += "</ul>"
        risk_html = f"""
        <div class="section-card">
          <h3>Risk Factors</h3>
          <p>{esc(risk_content)}</p>
          {risk_bullets}
        </div>
        """

        # MD&A
        item7 = sections_by_item.get("item7", {})
        mda_html = render_section_card("Financial Analysis (MD&A)", item7.get("summary"))

        # Financial statements
        item8 = sections_by_item.get("item8", {})
        fin_html = render_section_card("Financial Statements", item8.get("summary"))

        # Cybersecurity
        item1c = sections_by_item.get("item1c", {})
        cyber_html = render_section_card("Cybersecurity", item1c.get("summary"))

        # Governance
        item10 = sections_by_item.get("item10", {})
        item11 = sections_by_item.get("item11", {})
        gov_content = (item10.get("summary") or "") + "\n\n" + (item11.get("summary") or "")
        gov_html = render_section_card("Governance & Leadership", gov_content.strip())

        # Holdings table
        holders = c.get("holders", [])
        holdings_html = ""
        if holders:
            rows = ""
            for h in holders:
                rows += f"<tr><td>{esc(h['manager'])}</td><td>{fmt_shares(h['shares'])}</td><td>{fmt_currency(h['value'])}</td><td>{esc(h.get('quarter', ''))}</td></tr>"
            holdings_html = f"""
            <div class="section-card">
              <h3>Top Institutional Holders</h3>
              <table>
                <thead><tr><th>Manager</th><th>Shares</th><th>Value</th><th>Quarter</th></tr></thead>
                <tbody>{rows}</tbody>
              </table>
            </div>
            """
        else:
            holdings_html = render_section_card("Institutional Holdings", "No Form 13 holdings data available.")

        # Articles
        articles = c.get("articles", [])
        articles_html = ""
        if articles:
            items = ""
            for a in articles:
                link = a.get("link", "")
                title_text = esc(a.get("title", "Untitled"))
                source_text = esc(a.get("source", ""))
                date_text = esc(a.get("date", ""))
                if link:
                    items += f'<li><a href="{esc(link)}" target="_blank">{title_text}</a> <span class="meta">— {source_text}, {date_text}</span></li>'
                else:
                    items += f"<li>{title_text} <span class='meta'>— {source_text}, {date_text}</span></li>"
            articles_html = f"""
            <div class="section-card">
              <h3>Recent News Articles ({len(articles)})</h3>
              <ul class="article-list">{items}</ul>
            </div>
            """
        else:
            articles_html = render_section_card("News Articles", "No articles linked to this company.")

        company_sections.append(f"""
        <div class="company-banner" style="background: {color};">
          <h2>{esc(name)}</h2>
          {filing_info}
        </div>
        {business_html}
        {risk_html}
        {mda_html}
        {fin_html}
        {cyber_html}
        {gov_html}
        {holdings_html}
        {articles_html}
        """)

    # Comparative analysis
    comparative_html = ""
    if comparative and len(companies) > 1:
        comparative_html = f"""
        <div class="section-card">
          <h2>Comparative Analysis</h2>
          <p>{esc(comparative)}</p>
        </div>
        """

    # Graph stats
    node_rows = "".join(f"<tr><td>{esc(s['label'])}</td><td>{s['count']:,}</td></tr>" for s in node_stats)
    rel_rows = "".join(f"<tr><td>{esc(s['type'])}</td><td>{s['count']:,}</td></tr>" for s in rel_stats)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SEC EDGAR Knowledge Graph &mdash; Financial Report</title>
<style>
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{
    font-family: 'Segoe UI', system-ui, -apple-system, sans-serif;
    max-width: 1100px; margin: 0 auto; padding: 2rem;
    color: #2c3e50; background: #f5f6fa; line-height: 1.6;
  }}
  h1 {{
    font-size: 2rem; border-bottom: 3px solid #2c3e50;
    padding-bottom: 0.5rem; margin-bottom: 0.5rem;
  }}
  h2 {{ font-size: 1.5rem; margin: 0; }}
  h3 {{ font-size: 1.15rem; color: #2c3e50; margin-bottom: 0.5rem; }}
  h4 {{ font-size: 1rem; margin: 0.8rem 0 0.3rem; color: #555; }}
  .meta {{ color: #95a5a6; font-size: 0.85rem; }}
  .section-card {{
    background: #fff; border-radius: 8px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.08);
    padding: 1.5rem; margin-bottom: 1.25rem;
  }}
  .section-card p {{ margin-top: 0.3rem; }}
  .company-banner {{
    padding: 1.25rem 1.5rem; color: #fff;
    border-radius: 8px; margin: 2.5rem 0 1rem;
  }}
  .company-banner .meta {{ color: rgba(255,255,255,0.8); }}
  table {{
    width: 100%; border-collapse: collapse; margin-top: 0.5rem;
  }}
  thead th {{
    background: #2c3e50; color: #fff; text-align: left;
    padding: 10px 12px; font-weight: 600;
  }}
  td {{ padding: 8px 12px; border-bottom: 1px solid #eee; }}
  tr:nth-child(even) {{ background: #f8f9fa; }}
  .stat-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 1.5rem; }}
  .article-list {{ list-style: none; padding: 0; }}
  .article-list li {{
    padding: 8px 0; border-bottom: 1px solid #f0f0f0;
  }}
  .article-list a {{ color: #2980b9; text-decoration: none; }}
  .article-list a:hover {{ text-decoration: underline; }}
  ul {{ padding-left: 1.5rem; }}
  ul li {{ margin-bottom: 0.4rem; }}
  @media (max-width: 768px) {{
    .stat-grid {{ grid-template-columns: 1fr; }}
    body {{ padding: 1rem; }}
  }}
</style>
</head>
<body>

<h1>SEC EDGAR Knowledge Graph &mdash; Financial Report</h1>
<p class="meta">Generated on {now} | Source: Neo4j KG ({NEO4J_DATABASE})</p>

<div class="section-card" style="margin-top: 1.5rem;">
  <h2>Executive Summary</h2>
  <p>{esc(exec_summary)}</p>
</div>

{"".join(company_sections)}

{comparative_html}

<div class="section-card">
  <h2>Knowledge Graph Statistics</h2>
  <div class="stat-grid">
    <div>
      <h3>Nodes</h3>
      <table>
        <thead><tr><th>Label</th><th>Count</th></tr></thead>
        <tbody>{node_rows}</tbody>
      </table>
    </div>
    <div>
      <h3>Relationships</h3>
      <table>
        <thead><tr><th>Type</th><th>Count</th></tr></thead>
        <tbody>{rel_rows}</tbody>
      </table>
    </div>
  </div>
</div>

<p class="meta" style="text-align:center; margin-top: 2rem;">
  Generated from SEC EDGAR GraphRAG &mdash; Neo4j + OpenAI
</p>

</body>
</html>"""


# ============================================================
# MAIN
# ============================================================

def main():
    print("SEC EDGAR Knowledge Graph — Financial Report Generator")
    print(f"Connecting to {NEO4J_URI} (database: {NEO4J_DATABASE})")

    # 1. Fetch companies
    print("\nFetching companies...")
    companies = query_companies()
    if not companies:
        print("No companies found in the Knowledge Graph!")
        driver.close()
        return

    for c in companies:
        name = (c["names"] or [c["name"] or "Unknown"])[0]
        print(f"  Found: {name} (cusip6={c['cusip6']})")

    # 2. Fetch per-company data
    for c in companies:
        name = (c["names"] or [c["name"] or "Unknown"])[0]
        print(f"\nFetching data for {name}...")

        c["sections"] = query_sections(c["cusip6"])
        print(f"  {len(c['sections'])} section summaries")

        c["risk_subsections"] = query_risk_subsections(c["cusip6"])
        print(f"  {len(c['risk_subsections'])} risk subsections")

        c["holders"] = query_holdings(c["cusip6"])
        print(f"  {len(c['holders'])} institutional holders")

        c["articles"] = query_articles(c["cusip6"])
        print(f"  {len(c['articles'])} articles")

    # 3. Graph statistics
    print("\nFetching graph statistics...")
    node_stats, rel_stats = query_graph_stats()

    # 4. LLM calls
    print("\nGenerating executive summary (LLM)...")
    exec_summary = generate_executive_summary(companies)

    comparative = None
    if len(companies) > 1:
        print("Generating comparative analysis (LLM)...")
        comparative = generate_comparative_analysis(companies)

    # 5. Render & write HTML
    print("\nRendering HTML report...")
    report_html = render_report(companies, exec_summary, comparative, node_stats, rel_stats)

    output_path = os.path.join(ROOT_DIR, "report.html")
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(report_html)

    print(f"\nReport written to {output_path}")
    print(f"File size: {len(report_html):,} bytes")

    driver.close()
    print("Done!")


if __name__ == "__main__":
    main()
