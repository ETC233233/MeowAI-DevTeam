from contextlib import closing
import hashlib,json,os,re,sqlite3,subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from urllib.parse import quote

DEST,BRANCH="https://github.com/ETC233233/MeowAI-DevTeam.git","refs/heads/test/dot-pr-wake"
SPARSE=frozenset({"execution.requested","decision.requested","report.submitted","run.failed"})

def opaque_marker(b:str,tid:str,seq:int)->tuple[str,str]:
    i=hashlib.sha256(f"MeowAI/hub/wake/v1/{b}/{tid}/{seq}".encode()).hexdigest()
    return f"wake/{i}.json",json.dumps({"version":1,"id":i},separators=(",",":"))+"\n"

def publish_pr_marker(b:str,tid:str,seq:int)->tuple[str,bool]:
    path,body=opaque_marker(b,tid,seq)
    with TemporaryDirectory(prefix="meowai-wake-") as d:
        env=dict(os.environ,GIT_TERMINAL_PROMPT="0",GCM_INTERACTIVE="Never",GIT_AUTHOR_NAME="MeowAI Wake Relay",GIT_AUTHOR_EMAIL="meowai-wake@users.noreply.github.com",GIT_COMMITTER_NAME="MeowAI Wake Relay",GIT_COMMITTER_EMAIL="meowai-wake@users.noreply.github.com")
        g=lambda *a,inp=None,chk=True:subprocess.run(["git","-c","credential.interactive=false","-c","commit.gpgsign=false",*a],cwd=d,env=env,input=inp,capture_output=True,text=True,encoding="utf-8",check=chk,timeout=30)
        g("init","-q")
        for _ in range(3):
            g("fetch","-q","--depth=1",DEST,BRANCH); hd=g("rev-parse","FETCH_HEAD").stdout.strip()
            p=g("show",f"{hd}:{path}",chk=False)
            if p.returncode==0:
                if p.stdout.replace("\r\n","\n")!=body: raise ValueError("mismatch")
                return path,False
            bl=g("hash-object","-w","--stdin",inp=body).stdout.strip()
            g("read-tree",hd); g("update-index","--add","--cacheinfo",f"100644,{bl},{path}")
            cm=g("commit-tree",g("write-tree").stdout.strip(),"-p",hd,inp="MeowAI sparse wake\n").stdout.strip()
            if g("push",DEST,f"{cm}:{BRANCH}",chk=False).returncode==0: return path,True
        raise RuntimeError("ff failed")

class FeedbackRelay:
    def __init__(self,sdb:Path,bdbs:dict[str,Path|None],*,publisher=publish_pr_marker,clock=time):
        self.sdb,self.bdbs,self.pub,self.clock=sdb,bdbs,publisher,clock
        with closing(sqlite3.connect(self.sdb,timeout=5)) as c:
            c.executescript("CREATE TABLE IF NOT EXISTS nw(b TEXT,t TEXT,seq INT,ts REAL,PRIMARY KEY(b,t));CREATE TABLE IF NOT EXISTS nox(b TEXT,t TEXT,seq INT,st TEXT,att INT DEFAULT 0,nr REAL DEFAULT 0,mp TEXT,err TEXT,ts REAL,PRIMARY KEY(b,t,seq));")
    def watch(self,b:str,tid:str,*,from_seq:int=0):
        if not self.bdbs.get(b) or not re.fullmatch("[a-f0-9]{32}",tid):
            raise ValueError("unsupported task binding")
        with closing(sqlite3.connect(self.sdb,timeout=5)) as c:
            c.execute("INSERT OR IGNORE INTO nw VALUES(?,?,?,?)",(b,tid,from_seq,self.clock())); c.commit()
    def status_map(self,b:str)->dict[str,str]:
        with closing(sqlite3.connect(self.sdb,timeout=5)) as c:
            out={r[0]:"watching" for r in c.execute("SELECT t FROM nw WHERE b=?",(b,))}
            for t,st in c.execute("SELECT t,st FROM nox WHERE b=? ORDER BY seq",(b,)):
                if t in out: out[t]=st
            return out
    def tick(self)->int:
        sent=0
        with closing(sqlite3.connect(self.sdb,timeout=5)) as c:
            for b,tid,lseq in c.execute("SELECT b,t,seq FROM nw").fetchall():
                db=self.bdbs.get(b)
                if not db or not db.exists(): continue
                uri="file:"+quote(db.resolve().as_posix(),safe="/:")+"?mode=ro"
                try:
                    with closing(sqlite3.connect(uri,uri=True,timeout=4)) as sc:
                        sc.execute("PRAGMA query_only=ON")
                        rows=sc.execute("SELECT seq,json_extract(envelope,'$.type'),json_extract(envelope,'$.status') FROM events WHERE task_id=? AND seq>? ORDER BY seq LIMIT 200",(tid,int(lseq))).fetchall()
                except sqlite3.Error: continue
                ms=int(lseq)
                for s,et,status in rows:
                    ms=int(s)
                    if et in SPARSE and (et!="run.failed" or status=="failed"): c.execute("INSERT OR IGNORE INTO nox VALUES(?,?,?,'pending',0,0,NULL,NULL,?)",(b,tid,ms,self.clock()))
                if ms!=int(lseq): c.execute("UPDATE nw SET seq=? WHERE b=? AND t=?",(ms,b,tid))
            c.commit()
            due=c.execute("SELECT b,t,seq,att FROM nox WHERE st='pending' AND nr<=? ORDER BY ts LIMIT 20",(self.clock(),)).fetchall()
        for b,tid,seq,att in due:
            try: mp,_=self.pub(b,tid,int(seq))
            except Exception as e:
                na=int(att)+1; dl=min(300,2**min(na,8))
                with closing(sqlite3.connect(self.sdb,timeout=5)) as c:
                    c.execute("UPDATE nox SET att=?,nr=?,err=?,ts=? WHERE b=? AND t=? AND seq=? AND st='pending'",(na,self.clock()+dl,type(e).__name__,self.clock(),b,tid,int(seq))); c.commit()
                continue
            with closing(sqlite3.connect(self.sdb,timeout=5)) as c:
                c.execute("UPDATE nox SET st='sent',mp=?,err=NULL,ts=? WHERE b=? AND t=? AND seq=?",(mp,self.clock(),b,tid,int(seq))); c.commit()
            sent+=1
        return sent
