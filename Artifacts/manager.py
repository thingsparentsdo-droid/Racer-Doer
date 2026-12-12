import database
from datetime import datetime
from dateutil.relativedelta import relativedelta
from typing import List, Dict, Any

class FadManager:
    @staticmethod
    def get_active_fads(target_date: str) -> List[Dict[str, Any]]:
        # Logic to fetch fads active on a specific date
        # For simplicity, we'll fetch all and filter in python or 
        # let the DB handle it.
        fads = database.get_all_fads()
        active = []
        for f in fads:
            # If no end_date, it's still active
            if f['end_date'] is None or f['start_date'] <= target_date <= f['end_date']:
                active.append(f._asdict())
        return active

    @staticmethod
    def calculate_longevity(fad_id: int) -> str:
        fad = database.get_fad_by_id(fad_id)
        if not fad:
            return "N/A"
        
        start = datetime.strptime(fad['start_date'], '%Y-%m-%d')
        if fad['end_date'] is None:
            return "Ongoing"
        
        end = datetime.strptime(fad['end_date'], '%Y-%m-%d')
        diff = relativedelta(end, start)
        
        # Human readable duration: "X years, Y months, Z days"
        # Or just days for summary
        days = (end - start).days
        return f"{diff.years} years, {diff.months} months, {diff.days} days ({days} days)"

    @staticmethod
    def get_fad_summary() -> Dict[str, Any]:
        fads = database.get_all_fads()
        if not fads:
            return {"total": 0, "avg_duration": 0, "top_category": "None"}
        
        total_days = 0
        categories = []
        
        for f in fads:
            if f['end_date']:
                start = datetime.strptime(f['start_date'], '%Y-%m-%d')
                end = datetime.strptime(f['end_date'], '%Y-%m-%d')
                total_days += (end - start).days
            if f['category']:
                categories.append(f['category'])
        
        avg_duration = total_days / len(fads)
        top_category = max(set(categories), key=categories.count) if categories else "None"
        
        return {
            "total": len(fads),
            "avg_duration": round(avg_duration, 2),
            "top_category": top_category
        }

    @staticmethod
    def find_correlated_fads(fad_id: int) -> List[Dict[str, Any]]:
        fad = database.get_fad_by_id(fad_id)
        if not fad:
            return []
        
        start_date = datetime.strptime(fad['start_date'], '%Y-%m-%d')
        end_date = datetime.strptime(fad['end_date'], '%Y-%m-%d') if fad['end_date'] else datetime.now()
        
        all_fads = database.get_all_fads()
        correlated = []
        
        for f in all_fads:
            if f['id'] == fad_id:
                continue
            
            f_start = datetime.strptime(f['start_date'], '%Y-%m-%d')
            f_end = datetime.strptime(f['end_date'], '%Y-%m-%d') if f['end_date'] else datetime.now()
            
            # Check for time overlap: (StartA <= EndB) and (EndA >= StartB)
            if start_date <= f_end and end_date >= f_start:
                correlated.append(f._asdict())
        
        return correlated
