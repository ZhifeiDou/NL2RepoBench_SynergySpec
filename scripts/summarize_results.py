"""Summarize result/*.json files. Run with: python3 scripts/summarize_results.py"""
import json, glob, os, sys
rows = []
for f in sorted(glob.glob('result/*_*.json')):
    base = os.path.basename(f)
    if 'sweep' in base:
        continue
    try:
        d = json.load(open(f))
    except Exception:
        continue
    p = (d.get('post_process_result') or {}).get('pytest_results') or {}
    rows.append((d.get('pro_name'), d.get('arm'), d.get('status'),
                 p.get('passed', 0), p.get('total', 0)))
for r in rows:
    print(f'{r[0]:>30} {r[1]:>12} {r[2]:>10}  {r[3]:>4}/{r[4]}')
baseline = [r for r in rows if r[1] == 'baseline']
synergy = [r for r in rows if r[1] == 'synergyspec']
print(f'\nbaseline tasks: {len(baseline)}')
print(f'synergyspec tasks: {len(synergy)}')
print(f'TOTAL result files: {len(rows)}')
