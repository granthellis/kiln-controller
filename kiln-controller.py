#!/usr/bin/env python

import time
import os
import sys
import signal
import logging
import json
import datetime

import bottle
import gevent
import geventwebsocket
#from bottle import post, get
from gevent.pywsgi import WSGIServer
from geventwebsocket.handler import WebSocketHandler
from geventwebsocket import WebSocketError

# try/except removed here on purpose so folks can see why things break
import config

logging.basicConfig(level=config.log_level, format=config.log_format)
log = logging.getLogger("kiln-controller")
log.info("Starting kiln controller")

script_dir = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, script_dir + '/lib/')
profile_path = config.kiln_profiles_directory

from oven import SimulatedOven, RealOven, Profile
import holds
from ovenWatcher import OvenWatcher

app = bottle.Bottle()

if config.simulate == True:
    log.info("this is a simulation")
    oven = SimulatedOven()
else:
    log.info("this is a real kiln")
    oven = RealOven()
ovenWatcher = OvenWatcher(oven)
# this ovenwatcher is used in the oven class for restarts
oven.set_ovenwatcher(ovenWatcher)

def _shutdown(signum, frame):
    '''2026-10-09: a clean stop (systemctl stop / Ctrl-C) must NOT reboot
    the Pi. Python's default SIGTERM handling exits without running cleanup,
    so explicitly drop the relay and disarm the hardware watchdog (magic
    close) before we go.'''
    log.info("signal %d - shutting down cleanly" % signum)
    out = getattr(oven, "output", None)
    if out is not None:
        try:
            out.heater.value = out.off
        except Exception:
            pass
    wd = getattr(oven, "watchdog", None)
    if wd is not None:
        try:
            wd.disarm()
        except Exception as e:
            log.error("watchdog disarm failed: %s" % e)
    os._exit(0)

signal.signal(signal.SIGTERM, _shutdown)
signal.signal(signal.SIGINT, _shutdown)

@app.route('/')
def index():
    return bottle.redirect('/picoreflow/index.html')

@app.route('/state')
def state():
    return bottle.redirect('/picoreflow/state.html')

@app.get('/api/stats')
def handle_api():
    log.info("/api/stats command received")
    if hasattr(oven,'pid'):
        if hasattr(oven.pid,'pidstats'):
            return json.dumps(oven.pid.pidstats)

@app.get('/api/status')
def handle_api():
    log.info("/api/status command received")
    state = oven.get_state()
    # extra fields for clients (e.g. the Home Assistant integration) that are
    # not persisted in save_state() and so are not added to get_state() itself
    state['temp_scale'] = config.temp_scale
    if oven.state == "RUNNING" and isinstance(oven.start_time, datetime.datetime):
        # epoch start time lets clients compute a non-drifting projected finish
        state['start_time'] = oven.start_time.timestamp()
        state['time_remaining'] = max(0, oven.totaltime - oven.runtime)
        if oven.profile:
            # full [[time, temp], ...] target curve for the active run
            state['profile_data'] = oven.profile.data
    # 2026-10-09: fields for the HA safety alarms (stale temp / over limit)
    if oven.profile:
        state['profile_peak'] = max(temp for (t, temp) in oven.profile.data)
    wd = getattr(oven, "watchdog", None)
    state['watchdog'] = {
        "armed": bool(wd is not None and wd.armed),
        "timeout_s": getattr(config, "watchdog_timeout", 60),
    }
    return json.dumps(state)

@app.get('/api/profiles')
def handle_api_profiles():
    log.info("/api/profiles command received")
    return get_profiles()

@app.get('/api/profile_shapes')
def handle_api_profile_shapes():
    '''Per schedule: whether it gets a candle, its body length and where its
    peak hold sits in the body - what Home Assistant needs to plan a firing
    with any candle / peak-extra setting.'''
    shapes = {}
    for p in json.loads(get_profiles()):
        body = sorted(p.get('data') or [])
        if len(body) < 2:
            continue
        _, h = holds.compose(body, False, 0, 0, 0, 1)
        pk = h['peak']
        shapes[p['name']] = {
            'candle': bool(p.get('candle')),
            'candle_temp': body[0][1] if p.get('candle') else None,
            'body_s': body[-1][0],
            'peak': {'temp': pk['temp'], 'start_s': pk['start_s'],
                     'default_min': round(pk['default_s'] / 60, 3)},
        }
    return json.dumps({
        'candle_rate': config.candle_rate,
        'candle_start_temp': config.candle_start_temp,
        'candle_hold_min_default': config.candle_hold_min_default,
        'profiles': shapes,
    })

@app.get('/api/compose')
def handle_api_compose():
    '''Preview a run: /api/compose?profile=NAME&candle_min=180&peak_extra_min=30'''
    q = bottle.request.query
    profile = find_profile(q.get('profile'))
    if profile is None:
        return {"success": False, "error": "profile %s not found" % q.get('profile')}
    try:
        p = Profile(json.dumps(profile), candle_min=q.get('candle_min') or None,
                    peak_extra_min=q.get('peak_extra_min') or None)
    except holds.HoldError as e:
        return {"success": False, "error": str(e)}
    return json.dumps({"success": True, "data": p.data, "holds": p.holds,
                       "duration_s": p.get_duration()})

@app.get('/api')
def handle_api():
    log.info("/api GET command received")
    return json.dumps(oven.state)


@app.post('/api')
def handle_api():
    log.info("/api is alive")


    # run a kiln schedule
    if bottle.request.json['cmd'] == 'run':
        wanted = bottle.request.json['profile']
        log.info('api requested run of profile = %s' % wanted)

        # start at a specific minute in the schedule
        # for restarting and skipping over early parts of a schedule
        startat = 0;      
        if 'startat' in bottle.request.json:
            startat = bottle.request.json['startat']

        #Shut off seek if start time has been set
        allow_seek = True
        if startat > 0:
            allow_seek = False

        # get the wanted profile/kiln schedule
        profile = find_profile(wanted)
        if profile is None:
            return { "success" : False, "error" : "profile %s not found" % wanted }

        # per-firing holds (docs/candle-and-peak-holds.md): candle_min is the
        # whole candle hold (default config.candle_hold_min_default), and
        # peak_extra_min is added to the schedule's own top hold
        req = bottle.request.json
        try:
            # FIXME juggling of json should happen in the Profile class
            profile = Profile(json.dumps(profile),
                              candle_min=req.get('candle_min'),
                              peak_extra_min=req.get('peak_extra_min'))
        except holds.HoldError as e:
            log.error("run refused: %s" % e)
            return {"success": False, "error": str(e)}
        log.info("holds for this run: %s" % profile.holds)
        oven.run_profile(profile, startat=startat, allow_seek=allow_seek)
        if oven.state != "RUNNING":
            # run_profile() refused the start (2026-10-09: e.g. the hardware
            # watchdog is not armed - see the controller log). Make the
            # refusal visible to the caller instead of failing silently.
            return {"success": False,
                    "error": "run refused - see controller log "
                            "(watchdog not armed?)"}
        ovenWatcher.record(profile)

    # change the candle or peak hold of the running firing:
    #   {"cmd": "hold", "which": "candle"|"peak", "add_min": 30}
    #   {"cmd": "hold", "which": "candle", "end_now": true}
    #   {"cmd": "hold", "which": "candle"|"peak", "set_min": 15}
    #     set_min = the candle's whole hold, or the top hold's EXTRA minutes;
    #     up or down, a value below what is already held ends that hold now
    if bottle.request.json['cmd'] == 'hold':
        req = bottle.request.json
        log.info("api hold command received: %s" % req)
        try:
            new = oven.adjust_hold(req.get('which'), add_min=req.get('add_min'),
                                   end_now=bool(req.get('end_now')),
                                   set_min=req.get('set_min'))
        except holds.HoldError as e:
            log.error("hold change refused: %s" % e)
            return {"success": False, "error": str(e)}
        return {"success": True, "holds": new, "totaltime": oven.totaltime}

    if bottle.request.json['cmd'] == 'pause':
        log.info("api pause command received")
        oven.state = 'PAUSED'

    if bottle.request.json['cmd'] == 'resume':
        log.info("api resume command received")
        oven.state = 'RUNNING'

    if bottle.request.json['cmd'] == 'stop':
        log.info("api stop command received")
        oven.abort_run()

    if bottle.request.json['cmd'] == 'memo':
        log.info("api memo command received")
        memo = bottle.request.json['memo']
        log.info("memo=%s" % (memo))

    # get stats during a run
    if bottle.request.json['cmd'] == 'stats':
        log.info("api stats command received")
        if hasattr(oven,'pid'):
            if hasattr(oven.pid,'pidstats'):
                return json.dumps(oven.pid.pidstats)

    return { "success" : True }

def find_profile(wanted):
    '''
    given a wanted profile name, find it and return the parsed
    json profile object or None.
    '''
    #load all profiles from disk
    profiles = get_profiles()
    json_profiles = json.loads(profiles)

    # find the wanted profile
    for profile in json_profiles:
        if profile['name'] == wanted:
            return profile
    return None

@app.route('/picoreflow/:filename#.*#')
def send_static(filename):
    log.debug("serving %s" % filename)
    return bottle.static_file(filename, root=os.path.join(os.path.dirname(os.path.realpath(sys.argv[0])), "public"))


def get_websocket_from_request():
    env = bottle.request.environ
    wsock = env.get('wsgi.websocket')
    if not wsock:
        abort(400, 'Expected WebSocket request.')
    return wsock


@app.route('/control')
def handle_control():
    wsock = get_websocket_from_request()
    log.info("websocket (control) opened")
    while True:
        try:
            message = wsock.receive()
            if message:
                log.info("Received (control): %s" % message)
                msgdict = json.loads(message)
                if msgdict.get("cmd") == "RUN":
                    log.info("RUN command received")
                    profile_obj = msgdict.get('profile')
                    if profile_obj:
                        profile_json = json.dumps(profile_obj)
                        try:
                            profile = Profile(profile_json,
                                              candle_min=msgdict.get('candle_min'),
                                              peak_extra_min=msgdict.get('peak_extra_min'))
                        except holds.HoldError as e:
                            log.error("run refused: %s" % e)
                            continue
                    oven.run_profile(profile)
                    ovenWatcher.record(profile)
                elif msgdict.get("cmd") == "SIMULATE":
                    log.info("SIMULATE command received")
                    #profile_obj = msgdict.get('profile')
                    #if profile_obj:
                    #    profile_json = json.dumps(profile_obj)
                    #    profile = Profile(profile_json)
                    #simulated_oven = Oven(simulate=True, time_step=0.05)
                    #simulation_watcher = OvenWatcher(simulated_oven)
                    #simulation_watcher.add_observer(wsock)
                    #simulated_oven.run_profile(profile)
                    #simulation_watcher.record(profile)
                elif msgdict.get("cmd") == "STOP":
                    log.info("Stop command received")
                    oven.abort_run()
            time.sleep(1)
        except WebSocketError as e:
            log.error(e)
            break
    log.info("websocket (control) closed")


@app.route('/storage')
def handle_storage():
    wsock = get_websocket_from_request()
    log.info("websocket (storage) opened")
    while True:
        try:
            message = wsock.receive()
            if not message:
                break
            log.debug("websocket (storage) received: %s" % message)

            try:
                msgdict = json.loads(message)
            except:
                msgdict = {}

            if message == "GET":
                log.info("GET command received")
                wsock.send(get_profiles())
            elif msgdict.get("cmd") == "DELETE":
                log.info("DELETE command received")
                profile_obj = msgdict.get('profile')
                if delete_profile(profile_obj):
                  msgdict["resp"] = "OK"
                wsock.send(json.dumps(msgdict))
                #wsock.send(get_profiles())
            elif msgdict.get("cmd") == "PUT":
                log.info("PUT command received")
                profile_obj = msgdict.get('profile')
                #force = msgdict.get('force', False)
                force = True
                if profile_obj:
                    #del msgdict["cmd"]
                    if save_profile(profile_obj, force):
                        msgdict["resp"] = "OK"
                    else:
                        msgdict["resp"] = "FAIL"
                    log.debug("websocket (storage) sent: %s" % message)

                    wsock.send(json.dumps(msgdict))
                    wsock.send(get_profiles())
            time.sleep(1) 
        except WebSocketError:
            break
    log.info("websocket (storage) closed")


@app.route('/config')
def handle_config():
    wsock = get_websocket_from_request()
    log.info("websocket (config) opened")
    while True:
        try:
            message = wsock.receive()
            wsock.send(get_config())
        except WebSocketError:
            break
        time.sleep(1)
    log.info("websocket (config) closed")


@app.route('/status')
def handle_status():
    wsock = get_websocket_from_request()
    ovenWatcher.add_observer(wsock)
    log.info("websocket (status) opened")
    while True:
        try:
            message = wsock.receive()
            wsock.send("Your message was: %r" % message)
        except WebSocketError:
            break
        time.sleep(1)
    log.info("websocket (status) closed")


def get_profiles():
    try:
        profile_files = os.listdir(profile_path)
    except:
        profile_files = []
    profiles = []
    for filename in profile_files:
        with open(os.path.join(profile_path, filename), 'r') as f:
            profiles.append(json.load(f))
    profiles = normalize_temp_units(profiles)
    return json.dumps(profiles)


def save_profile(profile, force=False):
    profile=add_temp_units(profile)
    filename = profile['name']+".json"
    filepath = os.path.join(profile_path, filename)
    if not force and os.path.exists(filepath):
        log.error("Could not write, %s already exists" % filepath)
        return False
    # the web-UI editor saves only {type, data, name}: keep the existing
    # file's candle marker (docs/candle-and-peak-holds.md, D10)
    existing = None
    if os.path.exists(filepath):
        try:
            with open(filepath) as f:
                existing = json.load(f)
        except (OSError, ValueError):
            existing = None
    profile = holds.keep_markers(profile, existing)
    profile_json = json.dumps(profile)
    with open(filepath, 'w+') as f:
        f.write(profile_json)
        f.close()
    log.info("Wrote %s" % filepath)
    return True

def add_temp_units(profile):
    """
    always store the temperature in degrees c
    this way folks can share profiles
    """
    if "temp_units" in profile:
        return profile
    profile['temp_units']="c"
    if config.temp_scale=="c":
        return profile
    if config.temp_scale=="f":
        profile=convert_to_c(profile);
        return profile

def convert_to_c(profile):
    newdata=[]
    for (secs,temp) in profile["data"]:
        temp = (5/9)*(temp-32)
        newdata.append((secs,temp))
    profile["data"]=newdata
    return profile

def convert_to_f(profile):
    newdata=[]
    for (secs,temp) in profile["data"]:
        temp = ((9/5)*temp)+32
        newdata.append((secs,temp))
    profile["data"]=newdata
    return profile

def normalize_temp_units(profiles):
    normalized = []
    for profile in profiles:
        if "temp_units" in profile:
            if config.temp_scale == "f" and profile["temp_units"] == "c": 
                profile = convert_to_f(profile)
                profile["temp_units"] = "f"
        normalized.append(profile)
    return normalized

def delete_profile(profile):
    profile_json = json.dumps(profile)
    filename = profile['name']+".json"
    filepath = os.path.join(profile_path, filename)
    os.remove(filepath)
    log.info("Deleted %s" % filepath)
    return True

def get_config():
    return json.dumps({"temp_scale": config.temp_scale,
        "time_scale_slope": config.time_scale_slope,
        "time_scale_profile": config.time_scale_profile,
        "kwh_rate": config.kwh_rate,
        "currency_type": config.currency_type})    

def main():
    ip = "0.0.0.0"
    port = config.listening_port
    log.info("listening on %s:%d" % (ip, port))

    server = WSGIServer((ip, port), app,
                        handler_class=WebSocketHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
