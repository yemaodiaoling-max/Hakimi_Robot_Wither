"""QQ model-call lifecycle records: qq_model_calls in the isolated QQ request database."""
from contextvars import ContextVar


class QQCallStore:
    """QQ invocation lifecycle only; existing monetary audit rows stay historical."""
    def __init__(self,database):
        self.database=database
        self.owner=ContextVar('qq_viewing_request_owner',default=None)
        with database.connect(write=True) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS qq_model_calls (
                id TEXT PRIMARY KEY,owner TEXT NOT NULL,model TEXT,role TEXT,purpose TEXT,
                state TEXT NOT NULL,started REAL NOT NULL,finished REAL,error_code TEXT,
                http_status INTEGER,provider_code TEXT)''')
            # Older databases predate the account fingerprint and profile name columns.
            columns={row['name'] for row in db.execute('PRAGMA table_info(qq_model_calls)')}
            for column in ('account','profile'):
                if column not in columns:
                    db.execute('ALTER TABLE qq_model_calls ADD COLUMN '+column+' TEXT')

    def start_call(self,request_id,model,role,purpose,now,*,account=None,profile=None):
        owner=self.owner.get()
        if not owner:raise ValueError('QQ call owner required')
        with self.database.connect(write=True) as db:
            db.execute('''INSERT INTO qq_model_calls (id,owner,model,role,purpose,state,started,account,profile)
                VALUES (?,?,?,?,?,'started',?,?,?)''',(request_id,owner,model,role,purpose,now,account,profile))

    def finish_call(self,request_id,state,now,failure=None):
        with self.database.connect(write=True) as db:
            db.execute('''UPDATE qq_model_calls SET state=?,finished=?,error_code=?,http_status=?,provider_code=?
                WHERE id=?''',(state,now,getattr(failure,'cause_code',getattr(failure,'code',None)),
                getattr(failure,'http_status',None),getattr(failure,'provider_code',None),request_id))

    def events_for(self,request_ids):
        with self.database.connect() as db:
            return [dict(row) for identity in request_ids for row in
                db.execute('SELECT * FROM qq_model_calls WHERE id=?',(identity,))]
