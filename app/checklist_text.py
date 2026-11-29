"""Read untranscribed checklist questions as text from the site's private PDFs."""
from functools import lru_cache
import re
import unicodedata
import fitz
from .check_layouts import check_specs
from .pdf_engine import template_path

QUESTION_COLUMNS={'26':(355,600),'05':(312,600),'06-transformer':(360,600),'06-rmu':(360,600)}


def _arabic(text):
    return sum(unicodedata.bidirectional(c) in ['AL','R'] for c in text)


def _normalize_word(word,characters):
    text=word[4]
    chars=[c for c in characters if word[0]-.2<=c['origin'][0]<=word[2]+.2 and word[1]<=c['origin'][1]<=word[3]]
    rtl=[c for c in chars if _arabic(c['c'])]
    if len(rtl)>1 and rtl[0]['origin'][0]<rtl[-1]['origin'][0]:
        text=text[::-1]
        text=re.sub(r'[A-Za-z0-9]+(?:[.,][0-9]+)*',lambda m:m[0][::-1],text)
    return unicodedata.normalize('NFKC',text).replace('\u00ad','').strip()


def question_text(page,clip,index):
    words=page.get_text('words',clip=clip)
    raw=page.get_text('rawdict',clip=clip)
    chars=[c for b in raw['blocks'] for line in b.get('lines',[]) for span in line['spans'] for c in span['chars']]
    lines=[]
    for word in sorted(words,key=lambda w:(w[1]+w[3])/2):
        # The printed row number is outside the question, not part of its wording.
        if word[0]>550 and word[4].strip('.،-)').isdigit() and int(word[4].strip('.،-)'))==index+1:continue
        centre=(word[1]+word[3])/2
        if not lines or abs(lines[-1][0]-centre)>max(3,(word[3]-word[1])*.45):lines.append([centre,[]])
        lines[-1][1].append(word)
    result=[]
    for _,line in lines:
        rtl=sum(_arabic(w[4]) for w in line)>0
        ordered=sorted(line,key=lambda w:w[0],reverse=rtl)
        result.append(' '.join(_normalize_word(w,chars) for w in ordered))
    text=re.sub(r'\s+',' ',' '.join(result)).strip()
    text=re.sub(r'\s+([،؛؟!.,:)\]])',r'\1',text)
    if not text or '\ufffd' in text or not any(c.isalpha() for c in text):return None
    return text


@lru_cache(maxsize=32)
def _template_labels(path,mtime,size,tag):
    with fitz.open(path) as doc:
        page=doc[0]
        specs=sorted((s for s in check_specs(tag,page,{}) if s['tag']==tag),key=lambda s:s['index'])
        centres=[(spec['box'][1]+spec['box'][3])/2 for spec in specs]
        labels={};x0,x1=QUESTION_COLUMNS[tag]
        for position,spec in enumerate(specs):
            y=centres[position]
            previous=centres[position-1] if position else y-(centres[1]-y) if len(centres)>1 else y-25
            following=centres[position+1] if position+1<len(specs) else y+(y-previous)
            clip=fitz.Rect(x0,(previous+y)/2,x1,(y+following)/2)&page.rect
            value=question_text(page,clip,spec['index'])
            if value:labels[spec['index']]=value
        return labels


def fill_template_labels(catalog):
    for tag in QUESTION_COLUMNS:
        labels={}
        try:
            path=template_path('06' if tag.startswith('06-') else tag)
            if path.is_file():
                stat=path.stat();labels=_template_labels(str(path),stat.st_mtime_ns,stat.st_size,tag)
        except (ValueError,RuntimeError,OSError,IndexError):
            pass
        for index,row in enumerate(catalog[tag]):
            row['label']=labels.get(index,'نص هذا البند غير متوفر في نسخة النموذج الحالية')
            row['textAvailable']=index in labels
    return catalog
