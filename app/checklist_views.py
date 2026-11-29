"""Inline originals for checklist wording that has not been transcribed/reviewed."""
from functools import lru_cache
import fitz
from .checklists import CHECK_COUNTS
from .check_layouts import check_specs
from .pdf_engine import template_path

# These question columns are right of the answer boxes in the reviewed originals.
QUESTION_COLUMNS={'26':(355,600),'05':(312,600),'06-transformer':(360,600),'06-rmu':(360,600)}


def checklist_row_image(tag,index):
    if tag not in QUESTION_COLUMNS or not 0<=index<CHECK_COUNTS[tag]:raise ValueError('بند فحص غير معروف')
    code='06' if tag.startswith('06-') else tag
    path=template_path(code)
    if not path.is_file():raise ValueError('النموذج غير متوفر: '+code)
    stat=path.stat()
    return _row_image(str(path),stat.st_mtime_ns,stat.st_size,code,tag,index)


@lru_cache(maxsize=128)
def _row_image(path,mtime,size,code,tag,index):
    with fitz.open(path) as doc:
        page=doc[0]
        specs=sorted((s for s in check_specs(tag if tag.startswith('06-') else code,page,{}) if s['tag']==tag),key=lambda s:s['index'])
        position=next((i for i,s in enumerate(specs) if s['index']==index),None)
        if position is None:raise ValueError('تعذر تحديد نص البند في النموذج')
        centres=[(spec['box'][1]+spec['box'][3])/2 for spec in specs]
        y=centres[position]
        previous=centres[position-1] if position else y-(centres[1]-y) if len(centres)>1 else y-25
        following=centres[position+1] if position+1<len(centres) else y+(y-previous)
        x0,x1=QUESTION_COLUMNS[tag]
        clip=fitz.Rect(x0,(previous+y)/2,x1,(y+following)/2)&page.rect
        return page.get_pixmap(matrix=fitz.Matrix(3,3),clip=clip,alpha=False).tobytes('png')
