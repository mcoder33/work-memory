"""Repair only demonstrably broken summaries from saved SQLite claims; never open raw logs."""
import json,re
from work_memory import digest,now,wrapped_summary,redact
PREFIX='Промежуточный отчёт основного агента; не независимая проверка:\n\n'

def repair_summaries(memory):
    result={'repaired':[],'unrecoverable':[]}
    for session in memory.db.execute('SELECT * FROM sessions WHERE summary IS NOT NULL').fetchall():
        old=json.loads(session['summary'])
        if old.get('repair'):continue
        if not any('[Сокращено;' in str(v) or wrapped_summary(str(v)) for v in old.values()):continue
        chosen=None
        for event in memory.db.execute("SELECT * FROM events WHERE session=? AND role='assistant' ORDER BY seq DESC",(session['id'],)):
            text=event['text'].removeprefix(PREFIX)
            if text.strip() and '[Сокращено;' not in text and not wrapped_summary(text):
                chosen=(event,text);break
        if chosen is None:
            result['unrecoverable'].append(session['id']);continue
        event,text=chosen
        # A labelled excerpt preserves readability without claiming complete coverage.
        paragraphs=text.split('\n\n');selected=[];used=0
        for paragraph in paragraphs:
            if used+len(paragraph)>4500:break
            selected.append(paragraph);used+=len(paragraph)+2
        if not selected:
            result['unrecoverable'].append(session['id']);continue
        report='\n\n'.join(selected)
        new=dict(old)
        new['summary']='Читаемый фрагмент сохранённого отчёта агента, не полная повторная консолидация и не независимая проверка.\n\n'+report+f"\n\nОснование: событие `{event['id']}`, {event['timestamp']}. Полный сохранённый текст доступен через show event_id."
        new['repair']={'kind':'saved-report-excerpt','event_id':event['id'],'quote':report[:1000],
                       'coverage':'not-reconsolidated','original_through_seq':session['through_seq']}
        memory.db.execute('INSERT OR IGNORE INTO session_summary_history VALUES(?,?,?,?,?,?,?)',
                          (digest([session['id'],session['summary'],session['through_seq']]),session['id'],session['summary'],session['through_seq'],'repair-readable-excerpt',json.dumps([new['repair']],ensure_ascii=False),now()))
        memory.db.execute('UPDATE sessions SET summary=? WHERE id=?',(json.dumps(new,ensure_ascii=False),session['id']))
        result['repaired'].append({'session':session['id'],'event_id':event['id'],'through_seq_unchanged':session['through_seq'],'excerpt':len(report)<len(text)})
    return result
