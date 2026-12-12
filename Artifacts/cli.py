import typer
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
import database
import manager
import json
import csv
from datetime import datetime
from typing import Optional

app = typer.Typer()
console = Console()

@app.command()
def add(name: str, description: str, start_date: str, category: str, end_date: Optional[str] = None):
    """Add a new fad to the database."""
    database.add_fad(name, description, start_date, end_date, category)
    console.print(Panel(f"Successfully added fad: {name}", title="Success"))

@app.command()
def list():
    """List all recorded fads with visual formatting."""
    fads = database.get_all_fads()
    table = Table(title="FadVent Database")
    
    table.add_column("ID", style="cyan")
    table.add_column("Name", style="magenta")
    table.add_column("Category", style="green")
    table.add_column("Start Date", style="yellow")
    table.add_column("End Date", style="yellow")
    table.add_column("Longevity", style="white")

    for f in fads:
        # Convert Row to dict or just access keys
        longevity = manager.FadManager.calculate_longevity(f['id'])
        status = "Active" if f['end_date'] is None else "Finished"
        color = "green" if status == "Active" else "red"
        
        table.add_row(
            str(f['id']),
            f['name'],
            f['category'],
            f['start_date'],
            f['end_date'] if f['end_date'] else "Ongoing",
            longevity,
            style=color
        )

    console.print(table)

@app.command()
def search(query: str = None, category: str = None, after: str = None):
    """Advanced search for fads."""
    results = database.search_fads(query, category, after)
    if not results:
        console.print("[yellow]No fads found matching your criteria.[/yellow]")
        return
    
    table = Table(title="Search Results")
    table.add_column("Name")
    table.add_column("Category")
    table.add_column("Start Date")
    
    for r in results:
        table.add_row(r['name'], r['category'], r['start_date'])
    
    console.print(table)

@app.command()
def summary():
    """Show summary statistics of all fads."""
    stats = manager.FadManager.get_fad_summary()
    console.print(Panel(
        f"Total Fads: {stats['total']}\n"
        f"Average Duration: {stats['avg_duration']} days\n"
        f"Top Category: {stats['top_category']}",
        title="FadVent Summary"
    ))

@app.command()
def export(format: str = "csv"):
    """Export all data to CSV or JSON."""
    fads = database.get_all_fads()
    if format.lower() == "csv":
        filename = "fads_export.csv"
        with open(filename, 'w', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(["id", "name", "description", "start_date", "end_date", "category"])
            for f in fads:
                writer.writerow([f['id'], f['name'], f['description'], f['start_date'], f['end_date'], f['category']])
        console.print(f"Exported to {filename}")
    elif format.lower() == "json":
        filename = "fads_export.json"
        with open(filename, 'w') as f:
            json.dump([dict(f) for f in fads], f)
        console.print(f"Exported to {filename}")
    else:
        console.print("[red]Invalid format. Use 'csv' or 'json'.[/red]")

@app.command()
def correlations(fad_id: int):
    """Find overlapping fads for a given ID."""
    correlated = manager.FadManager.find_correlated_fads(fad_id)
    if not correlated:
        console.print("No overlapping fads found.")
        return
    
    table = Table(title=f"Fads Correlated with ID {fad_id}")
    table.add_column("ID")
    table.add_column("Name")
    table.add_column("Category")
    
    for c in correlated:
        table.add_row(str(c['id']), c['name'], c['category'])
    
    console.print(table)

if __name__ == "__main__":
    app()
