"""Persistent watcher state (one JSON row plus event, call and video-history tables) and the stale-result sentinel."""
import json
import threading


STALE=object()


class WatchState:
    def __init__(self,database,room):
        self.database=database
        self.lock=threading.RLock()
        with database.connect(write=True) as db:
            db.execute('CREATE TABLE IF NOT EXISTS watcher_state (id INTEGER PRIMARY KEY,value TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS watcher_events (at REAL,kind TEXT,details TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS watcher_calls (request_id TEXT PRIMARY KEY,kind TEXT)')
            db.execute('''CREATE TABLE IF NOT EXISTS video_history (
                bvid TEXT PRIMARY KEY,selected_at REAL,updated_at REAL,selection_reason TEXT,
                observations INTEGER DEFAULT 0,interest TEXT DEFAULT 'neutral',decision TEXT DEFAULT '',
                summary TEXT DEFAULT '',coverage TEXT DEFAULT '[]',evidence_ids TEXT DEFAULT '[]',
                status TEXT DEFAULT 'selected')''')
            db.execute('CREATE TABLE IF NOT EXISTS video_selection_hints (bvid TEXT PRIMARY KEY,topic TEXT,source TEXT)')
            db.execute('INSERT OR IGNORE INTO watcher_state VALUES (1,?)',(json.dumps(dict(
                state='BROWSING',room_id=room,live_session=None,video=None,bookmark=None,
                watch_epoch=0,offline_count=0,last_status_at=0,live_position=0,
                paused_day=None,last_error=None,next_observation_at=0,understanding_state='NOT_OBSERVED')),))

    def snapshot(self):
        with self.lock,self.database.connect() as db:
            return json.loads(db.execute('SELECT value FROM watcher_state WHERE id=1').fetchone()[0])

    def change(self,function):
        with self.lock,self.database.connect(write=True) as db:
            state=json.loads(db.execute('SELECT value FROM watcher_state WHERE id=1').fetchone()[0])
            function(state)
            db.execute('UPDATE watcher_state SET value=? WHERE id=1',(json.dumps(state,allow_nan=False),))
            return state

    def log(self,kind,details,now):
        with self.database.connect(write=True) as db:
            db.execute('INSERT INTO watcher_events VALUES (?,?,?)',(now,kind,json.dumps(details,allow_nan=False)))
