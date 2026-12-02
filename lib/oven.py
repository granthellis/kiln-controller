import threading
import time
import datetime
import logging
import json
import config
import os
import digitalio
import busio
import adafruit_bitbangio as bitbangio
import statistics

import holds

log = logging.getLogger(__name__)

class DupFilter(object):
    def __init__(self):
        self.msgs = set()

    def filter(self, record):
        rv = record.msg not in self.msgs
        self.msgs.add(record.msg)
        return rv

class Duplogger():
    def __init__(self):
        self.log = logging.getLogger("%s.dupfree" % (__name__))
        dup_filter = DupFilter()
        self.log.addFilter(dup_filter)
    def logref(self):
        return self.log

duplog = Duplogger().logref()

class Output(object):
    '''This represents a GPIO output that controls a solid
    state relay to turn the kiln elements on and off.
    inputs
        config.gpio_heat
        config.gpio_heat_invert
    '''
    def __init__(self):
        self.active = False
        self.heater = digitalio.DigitalInOut(config.gpio_heat) 
        self.heater.direction = digitalio.Direction.OUTPUT 
        self.off = config.gpio_heat_invert
        self.on = not self.off
        # 2026-10-09: drive the relay explicitly off at construction so a
        # fresh boot (or a watchdog reboot) can never leave the elements on,
        # even before the control loop runs its first cycle.
        self.heater.value = self.off

    def heat(self,sleepfor):
        self.heater.value = self.on
        time.sleep(sleepfor)

    def cool(self,sleepfor):
        '''no active cooling, so sleep'''
        self.heater.value = self.off
        time.sleep(sleepfor)

# wrapper for blinka board
class Board(object):
    '''This represents a blinka board where this code
    runs.
    '''
    def __init__(self):
        log.info("board: %s" % (self.name))
        self.temp_sensor.start()

class RealBoard(Board):
    '''Each board has a thermocouple board attached to it.
    Any blinka board that supports SPI can be used. The
    board is automatically detected by blinka.
    '''
    def __init__(self):
        self.name = None
        self.load_libs()
        self.temp_sensor = self.choose_tempsensor()
        Board.__init__(self) 

    def load_libs(self):
        import board
        self.name = board.board_id

    def choose_tempsensor(self):
        if config.max31855:
            return Max31855()
        if config.max31856:
            return Max31856()

class SimulatedBoard(Board):
    '''Simulated board used during simulations.
    See config.simulate
    '''
    def __init__(self):
        self.name = "simulated"
        self.temp_sensor = TempSensorSimulated()
        Board.__init__(self) 

class TempSensor(threading.Thread):
    '''Used by the Board class. Each Board must have
    a TempSensor.
    '''
    def __init__(self):
        threading.Thread.__init__(self)
        self.daemon = True
        self.time_step = config.sensor_time_wait
        self.status = ThermocoupleTracker()

class TempSensorSimulated(TempSensor):
    '''Simulates a temperature sensor '''
    def __init__(self):
        TempSensor.__init__(self)
        self.simulated_temperature = config.sim_t_env
    def temperature(self):
        return self.simulated_temperature

class TempSensorReal(TempSensor):
    '''real temperature sensor that takes many measurements
       during the time_step
       inputs
           config.temperature_average_samples 
    '''
    def __init__(self):
        TempSensor.__init__(self)
        self.sleeptime = self.time_step / float(config.temperature_average_samples)
        self.temptracker = TempTracker() 
        self.spi_setup()
        self.cs = digitalio.DigitalInOut(config.spi_cs)

    def spi_setup(self):
        if(hasattr(config,'spi_sclk') and
           hasattr(config,'spi_mosi') and
           hasattr(config,'spi_miso')):
            self.spi = bitbangio.SPI(config.spi_sclk, config.spi_mosi, config.spi_miso)
            log.info("Software SPI selected for reading thermocouple")
        else:
            import board
            self.spi = board.SPI();
            log.info("Hardware SPI selected for reading thermocouple")

    def get_temperature(self):
        '''read temp from tc and convert if needed'''
        try:
            temp = self.raw_temp() # raw_temp provided by subclasses
            if config.temp_scale.lower() == "f":
                temp = (temp*9/5)+32
            self.status.good()
            return temp
        except ThermocoupleError as tce:
            if tce.ignore:
                log.error("Problem reading temp (ignored) %s" % (tce.message))
                self.status.good()
            else:
                log.error("Problem reading temp %s" % (tce.message))
                self.status.bad()
        return None

    def temperature(self):
        '''average temp over a duty cycle'''
        return self.temptracker.get_avg_temp()

    def run(self):
        while True:
            temp = self.get_temperature()
            if temp:
                self.temptracker.add(temp)
            time.sleep(self.sleeptime)

class TempTracker(object):
    '''creates a sliding window of N temperatures per
       config.sensor_time_wait
    '''
    def __init__(self):
        self.size = config.temperature_average_samples
        self.temps = [0 for i in range(self.size)]
  
    def add(self,temp):
        self.temps.append(temp)
        while(len(self.temps) > self.size):
            del self.temps[0]

    def get_avg_temp(self, chop=25):
        '''
        take the median of the given values. this used to take an avg
        after getting rid of outliers. median works better.
        '''
        return statistics.median(self.temps)

class ThermocoupleTracker(object):
    '''Keeps sliding window to track successful/failed calls to get temp
       over the last two duty cycles.
    '''
    def __init__(self):
        self.size = config.temperature_average_samples * 2 
        self.status = [True for i in range(self.size)]
        self.limit = 30

    def good(self):
        '''True is good!'''
        self.status.append(True)
        del self.status[0]

    def bad(self):
        '''False is bad!'''
        self.status.append(False)
        del self.status[0]

    def error_percent(self):
        errors = sum(i == False for i in self.status) 
        return (errors/self.size)*100

    def over_error_limit(self):
        if self.error_percent() > self.limit:
            return True
        return False

class Max31855(TempSensorReal):
    '''each subclass expected to handle errors and get temperature'''
    def __init__(self):
        TempSensorReal.__init__(self)
        log.info("thermocouple MAX31855")
        import adafruit_max31855
        self.thermocouple = adafruit_max31855.MAX31855(self.spi, self.cs)

    def raw_temp(self):
        try:
            return self.thermocouple.temperature_NIST
        except RuntimeError as rte:
            if rte.args and rte.args[0]:
                raise Max31855_Error(rte.args[0])
            raise Max31855_Error('unknown')

class ThermocoupleError(Exception):
    '''
    thermocouple exception parent class to handle mapping of error messages
    and make them consistent across adafruit libraries. Also set whether
    each exception should be ignored based on settings in config.py.
    '''
    def __init__(self, message):
        self.ignore = False
        self.message = message
        self.map_message()
        self.set_ignore()
        super().__init__(self.message)

    def set_ignore(self):
        if self.message == "not connected" and config.ignore_tc_lost_connection == True:
            self.ignore = True
        if self.message == "short circuit" and config.ignore_tc_short_errors == True:
            self.ignore = True
        if self.message == "unknown" and config.ignore_tc_unknown_error == True:
            self.ignore = True
        if self.message == "cold junction range fault" and config.ignore_tc_cold_junction_range_error == True:
            self.ignore = True
        if self.message == "thermocouple range fault" and config.ignore_tc_range_error == True:
            self.ignore = True
        if self.message == "cold junction temp too high" and config.ignore_tc_cold_junction_temp_high == True:
            self.ignore = True
        if self.message == "cold junction temp too low" and config.ignore_tc_cold_junction_temp_low == True:
            self.ignore = True
        if self.message == "thermocouple temp too high" and config.ignore_tc_temp_high == True:
            self.ignore = True
        if self.message == "thermocouple temp too low" and config.ignore_tc_temp_low == True:
            self.ignore = True
        if self.message == "voltage too high or low" and config.ignore_tc_voltage_error == True:
            self.ignore = True

    def map_message(self):
        try:
            self.message = self.map[self.orig_message]
        except KeyError:
            self.message = "unknown"

class Max31855_Error(ThermocoupleError):
    '''
    All children must set self.orig_message and self.map
    '''
    def __init__(self, message):
        self.orig_message = message
        # this purposefully makes "fault reading" and
        # "Total thermoelectric voltage out of range..." unknown errors
        self.map = {
            "thermocouple not connected" : "not connected",
            "short circuit to ground" : "short circuit",
            "short circuit to power" : "short circuit",
            }
        super().__init__(message)

class Max31856_Error(ThermocoupleError):
    def __init__(self, message):
        self.orig_message = message
        self.map = {
            "cj_range" : "cold junction range fault",
            "tc_range" : "thermocouple range fault",
            "cj_high"  : "cold junction temp too high",
            "cj_low"   : "cold junction temp too low",
            "tc_high"  : "thermocouple temp too high",
            "tc_low"   : "thermocouple temp too low",
            "voltage"  : "voltage too high or low", 
            "open_tc"  : "not connected"
            }
        super().__init__(message)

class Max31856(TempSensorReal):
    '''each subclass expected to handle errors and get temperature'''
    def __init__(self):
        TempSensorReal.__init__(self)
        log.info("thermocouple MAX31856")
        import adafruit_max31856
        self.thermocouple = adafruit_max31856.MAX31856(self.spi,self.cs,
                                        thermocouple_type=config.thermocouple_type)
        if (config.ac_freq_50hz == True):
            self.thermocouple.noise_rejection = 50
        else:
            self.thermocouple.noise_rejection = 60

    def raw_temp(self):
        # The underlying adafruit library does not throw exceptions
        # for thermocouple errors. Instead, they are stored in 
        # dict named self.thermocouple.fault. Here we check that
        # dict for errors and raise an exception.
        # and raise Max31856_Error(message)
        temp = self.thermocouple.temperature
        for k,v in self.thermocouple.fault.items():
            if v:
                raise Max31856_Error(k)
        return temp

class Oven(threading.Thread):
    '''parent oven class. this has all the common code
       for either a real or simulated oven'''
    def __init__(self):
        threading.Thread.__init__(self)
        self.daemon = True
        self.temperature = 0
        self.time_step = config.sensor_time_wait
        # 2026-10-09: hardware watchdog handle; set by RealOven, None for
        # SimulatedOven. run_profile() refuses to fire while a real oven's
        # watchdog is not armed.
        self.watchdog = None
        self.reset()

    def reset(self):
        self.cost = 0
        self.state = "IDLE"
        self.profile = None
        self.start_time = 0
        self.runtime = 0
        self.totaltime = 0
        self.target = 0
        self.heat = 0
        self.heat_rate = 0
        self.heat_rate_temps = []
        self.pid = PID(ki=config.pid_ki, kd=config.pid_kd, kp=config.pid_kp)
        self.catching_up = False

    @staticmethod
    def get_start_from_temperature(profile, temp):
        target_temp = profile.get_target_temperature(0)
        if temp > target_temp + 5:
            startat = profile.find_next_time_from_temperature(temp)
            log.info("seek_start is in effect, starting at: {} s, {} deg".format(round(startat), round(temp)))
        else:
            startat = 0
        return startat

    def set_heat_rate(self,runtime,temp):
        '''heat rate is the heating rate in degrees/hour
        '''
        # arbitrary number of samples
        # the time this covers changes based on a few things
        numtemps = 60
        self.heat_rate_temps.append((runtime,temp))
         
        # drop old temps off the list
        if len(self.heat_rate_temps) > numtemps:
            self.heat_rate_temps = self.heat_rate_temps[-1*numtemps:]
        time2 = self.heat_rate_temps[-1][0]
        time1 = self.heat_rate_temps[0][0]
        temp2 = self.heat_rate_temps[-1][1]
        temp1 = self.heat_rate_temps[0][1]
        if time2 > time1:
            self.heat_rate = ((temp2 - temp1) / (time2 - time1))*3600

    def run_profile(self, profile, startat=0, allow_seek=True):
        # 2026-10-09 fail-closed: a real kiln must never start unless the
        # hardware watchdog is armed - a Pi freeze mid-firing would
        # otherwise leave the elements on with nothing to reset the machine.
        if (not config.simulate
                and getattr(config, "watchdog", False)
                and getattr(self, "watchdog", None) is None):
            log.error("Refusing to start firing: hardware watchdog is not "
                      "armed (watchdog_fail_closed=%s). See the controller "
                      "log for the arm error." %
                      getattr(config, "watchdog_fail_closed", True))
            return
        log.debug('run_profile run on thread' + threading.current_thread().name)
        runtime = startat * 60
        if allow_seek:
            if self.state == 'IDLE':
                if config.seek_start:
                    temp = self.board.temp_sensor.temperature()  # Defined in a subclass
                    runtime += self.get_start_from_temperature(profile, temp)

        self.reset()
        self.startat = startat * 60
        self.runtime = runtime
        self.start_time = datetime.datetime.now() - datetime.timedelta(seconds=self.startat)
        self.profile = profile
        self.totaltime = profile.get_duration()
        self.state = "RUNNING"
        log.info("Running schedule %s starting at %d minutes" % (profile.name,startat))
        log.info("Starting")

    def adjust_hold(self, which, add_min=None, end_now=False, set_min=None):
        '''Change the candle or peak hold of the running firing.

        Recomposes only the run after the current runtime (the watcher holds
        the same Profile, so the web UI follows) and returns the new holds.
        Raises holds.HoldError when the change is refused.'''
        if self.state not in ("RUNNING", "PAUSED") or not self.profile:
            raise holds.HoldError("no firing is running")
        if end_now:
            if which != 'candle':
                raise holds.HoldError("only the candle can be ended early")
            self.profile.end_candle(self.runtime)
            change = "end now"
        elif set_min is not None:
            self.profile.set_hold(which, set_min, self.runtime)
            change = "set %s min" % set_min
        else:
            self.profile.extend_hold(which, add_min, self.runtime)
            change = "+%s min" % add_min
        self.totaltime = self.profile.get_duration()
        log.info("hold changed: %s %s at runtime %d s -> holds %s, total %d s" % (
            which, change,
            self.runtime, self.profile.holds, self.totaltime))
        # the control loop saves the restart state every pass; don't write
        # the same file from this (request) thread as well
        return self.profile.holds

    def abort_run(self):
        self.reset()
        self.save_automatic_restart_state()

    def get_start_time(self):
        return datetime.datetime.now() - datetime.timedelta(milliseconds = self.runtime * 1000)

    @staticmethod
    def schedule_must_wait(target, temp, slope):
        '''True when the kiln is *behind* the schedule and its clock must
        pause for it.

        "Behind" means short of the target in the direction the schedule is
        moving: too cold on a rising ramp or a hold, too hot on a falling
        ramp. Pausing there is what lets a deliberately over-ambitious ramp
        run at full power (or a drop fall as fast as the kiln can cool).

        When the kiln is *ahead* - overshot past a slow rising ramp, or
        cooled faster than a falling one - the schedule keeps running so
        target and temperature converge, instead of freezing the firing
        while the kiln coasts back. 2026-11-08: a 1 C/min ramp overshot to
        37.9 C against a 28.8 C target and the old symmetric rule froze the
        schedule for 28 minutes while the kiln cooled back into the window.
        '''
        too_cold = target - temp > config.pid_control_window
        too_hot = temp - target > config.pid_control_window
        return (too_cold and slope >= 0) or (too_hot and slope < 0)

    def kiln_must_catch_up(self):
        '''shift the whole schedule forward in time by one time_step
        to wait for the kiln to catch up (only while it is behind - see
        schedule_must_wait)'''
        if config.kiln_must_catch_up == True:
            temp = self.board.temp_sensor.temperature() + \
                config.thermocouple_offset
            slope = self.profile.get_target_slope(self.runtime)
            if self.schedule_must_wait(self.target, temp, slope):
                if self.target > temp:
                    log.info("kiln must catch up, too cold, shifting schedule")
                else:
                    log.info("kiln must catch up, too hot, shifting schedule")
                self.start_time = self.get_start_time()
                self.catching_up = True;
                return
            self.catching_up = False;

    def update_runtime(self):

        runtime_delta = datetime.datetime.now() - self.start_time
        if runtime_delta.total_seconds() < 0:
            runtime_delta = datetime.timedelta(0)

        self.runtime = runtime_delta.total_seconds()

    def update_target_temp(self):
        self.target = self.profile.get_target_temperature(self.runtime)

    def reset_if_emergency(self):
        '''reset if the temperature is way TOO HOT, or other critical errors detected'''
        if (self.board.temp_sensor.temperature() + config.thermocouple_offset >=
            config.emergency_shutoff_temp):
            log.info("emergency!!! temperature too high")
            if config.ignore_temp_too_high == False:
                self.abort_run()
        
        if self.board.temp_sensor.status.over_error_limit():
            log.info("emergency!!! too many errors in a short period")
            if config.ignore_tc_too_many_errors == False:
                self.abort_run()

    def reset_if_schedule_ended(self):
        if self.runtime > self.totaltime:
            log.info("schedule ended, shutting down")
            log.info("total cost = %s%.2f" % (config.currency_type,self.cost))
            self.abort_run()

    def update_cost(self):
        if self.heat:
            cost = (config.kwh_rate * config.kw_elements) * ((self.heat)/3600)
        else:
            cost = 0
        self.cost = self.cost + cost

    def get_state(self):
        temp = 0
        try:
            temp = self.board.temp_sensor.temperature() + config.thermocouple_offset
        except AttributeError as error:
            # this happens at start-up with a simulated oven
            temp = 0
            pass

        self.set_heat_rate(self.runtime,temp)

        state = {
            'cost': self.cost,
            'runtime': self.runtime,
            'temperature': temp,
            'target': self.target,
            'state': self.state,
            'heat': self.heat,
            'heat_rate': self.heat_rate,
            'totaltime': self.totaltime,
            'kwh_rate': config.kwh_rate,
            'currency_type': config.currency_type,
            'profile': self.profile.name if self.profile else None,
            'pidstats': self.pid.pidstats,
            'catching_up': self.catching_up,
        }
        # candle / peak holds of the run (docs/candle-and-peak-holds.md);
        # also what automatic_restart rebuilds the curve from
        if self.profile:
            state['holds'] = self.profile.holds
            state['phase'] = self.profile.phase(self.runtime)
        return state

    def save_state(self):
        with open(config.automatic_restart_state_file, 'w', encoding='utf-8') as f:
            json.dump(self.get_state(), f, ensure_ascii=False, indent=4)

    def state_file_is_old(self):
        '''returns True is state files is older than 15 mins default
                   False if younger
                   True if state file cannot be opened or does not exist
        '''
        if os.path.isfile(config.automatic_restart_state_file):
            state_age = os.path.getmtime(config.automatic_restart_state_file)
            now = time.time()
            minutes = (now - state_age)/60
            if(minutes <= config.automatic_restart_window):
                return False
        return True

    def save_automatic_restart_state(self):
        # only save state if the feature is enabled
        if not config.automatic_restarts == True:
            return False
        self.save_state()

    def should_i_automatic_restart(self):
        # only automatic restart if the feature is enabled
        if not config.automatic_restarts == True:
            return False
        if self.state_file_is_old():
            duplog.info("automatic restart not possible. state file does not exist or is too old.")
            return False

        with open(config.automatic_restart_state_file) as infile:
            d = json.load(infile)
        if d["state"] != "RUNNING":
            duplog.info("automatic restart not possible. state = %s" % (d["state"]))
            return False
        return True

    def automatic_restart(self):
        with open(config.automatic_restart_state_file) as infile: d = json.load(infile)
        startat = d["runtime"]/60
        filename = "%s.json" % (d["profile"])
        profile_path = os.path.abspath(os.path.join(os.path.dirname( __file__ ), '..', 'storage','profiles',filename))

        log.info("automatically restarting profile = %s at minute = %d" % (profile_path,startat))
        with open(profile_path) as infile:
            profile_json = json.dumps(json.load(infile))
        # rebuild the same curve, including live hold changes (D8); a state
        # file from before holds existed gets the schedule's defaults
        h = d.get("holds") or {}
        candle = (h.get("candle") or {}).get("hold_min")
        peak_extra = (h.get("peak") or {}).get("extra_min")
        profile = Profile(profile_json, candle_min=candle, peak_extra_min=peak_extra)
        self.run_profile(profile, startat=startat, allow_seek=False)  # We don't want a seek on an auto restart.
        self.cost = d["cost"]
        time.sleep(1)
        self.ovenwatcher.record(profile)

    def set_ovenwatcher(self,watcher):
        log.info("ovenwatcher set in oven class")
        self.ovenwatcher = watcher

    def run(self):
        while True:
            log.debug('Oven running on ' + threading.current_thread().name)
            # 2026-10-09: feed the hardware watchdog once per control-loop
            # iteration (covers IDLE, PAUSED and RUNNING). If this loop - or
            # the whole system - freezes, the watchdog reboots the Pi within
            # config.watchdog_timeout seconds and the relay drops.
            wd = getattr(self, "watchdog", None)
            if wd is not None:
                wd.feed()
            if self.state == "IDLE":
                if self.should_i_automatic_restart() == True:
                    self.automatic_restart()
                # belt and braces on top of Output's construction-time off:
                # keep the relay explicitly off while idle
                out = getattr(self, "output", None)
                if out is not None:
                    out.cool(0)
                time.sleep(1)
                continue
            if self.state == "PAUSED":
                self.start_time = self.get_start_time()
                self.update_runtime()
                self.update_target_temp()
                self.heat_then_cool()
                self.reset_if_emergency()
                self.reset_if_schedule_ended()
                continue
            if self.state == "RUNNING":
                self.update_cost()
                self.save_automatic_restart_state()
                self.kiln_must_catch_up()
                self.update_runtime()
                self.update_target_temp()
                self.heat_then_cool()
                self.reset_if_emergency()
                self.reset_if_schedule_ended()

class SimulatedOven(Oven):

    def __init__(self):
        self.board = SimulatedBoard()
        self.t_env = config.sim_t_env
        self.c_heat = config.sim_c_heat
        self.c_oven = config.sim_c_oven
        self.p_heat = config.sim_p_heat
        self.R_o_nocool = config.sim_R_o_nocool
        self.R_ho_noair = config.sim_R_ho_noair
        self.R_ho = self.R_ho_noair
        self.speedup_factor = config.sim_speedup_factor

        # set temps to the temp of the surrounding environment
        self.t = config.sim_t_env  # deg C or F temp of oven
        self.t_h = self.t_env #deg C temp of heating element

        super().__init__()

        self.start_time = self.get_start_time();

        # start thread
        self.start()
        log.info("SimulatedOven started")

    # runtime is in sped up time, start_time is actual time of day
    def get_start_time(self):
        return datetime.datetime.now() - datetime.timedelta(milliseconds = self.runtime * 1000 / self.speedup_factor)

    def update_runtime(self):
        runtime_delta = datetime.datetime.now() - self.start_time
        if runtime_delta.total_seconds() < 0:
            runtime_delta = datetime.timedelta(0)

        self.runtime = runtime_delta.total_seconds() * self.speedup_factor

    def update_target_temp(self):
        self.target = self.profile.get_target_temperature(self.runtime)

    def heating_energy(self,pid):
        # using pid here simulates the element being on for
        # only part of the time_step
        self.Q_h = self.p_heat * self.time_step * pid

    def temp_changes(self):
        #temperature change of heat element by heating
        self.t_h += self.Q_h / self.c_heat

        #energy flux heat_el -> oven
        self.p_ho = (self.t_h - self.t) / self.R_ho

        #temperature change of oven and heating element
        self.t += self.p_ho * self.time_step / self.c_oven
        self.t_h -= self.p_ho * self.time_step / self.c_heat

        #temperature change of oven by cooling to environment
        self.p_env = (self.t - self.t_env) / self.R_o_nocool
        self.t -= self.p_env * self.time_step / self.c_oven
        self.temperature = self.t
        self.board.temp_sensor.simulated_temperature = self.t

    def heat_then_cool(self):
        now_simulator = self.start_time + datetime.timedelta(milliseconds = self.runtime * 1000)
        pid = self.pid.compute(self.target,
                               self.board.temp_sensor.temperature() +
                               config.thermocouple_offset, now_simulator)

        heat_on = float(self.time_step * pid)
        heat_off = float(self.time_step * (1 - pid))

        self.heating_energy(pid)
        self.temp_changes()

        # self.heat is for the front end to display if the heat is on
        self.heat = 0.0
        if heat_on > 0:
            self.heat = heat_on

        log.info("simulation: -> %dW heater: %.0f -> %dW oven: %.0f -> %dW env" % (int(self.p_heat * pid),
            self.t_h,
            int(self.p_ho),
            self.t,
            int(self.p_env)))

        time_left = self.totaltime - self.runtime

        try:
            log.info("temp=%.2f, target=%.2f, error=%.2f, pid=%.2f, p=%.2f, i=%.2f, d=%.2f, heat_on=%.2f, heat_off=%.2f, run_time=%d, total_time=%d, time_left=%d" %
                (self.pid.pidstats['ispoint'],
                self.pid.pidstats['setpoint'],
                self.pid.pidstats['err'],
                self.pid.pidstats['pid'],
                self.pid.pidstats['p'],
                self.pid.pidstats['i'],
                self.pid.pidstats['d'],
                heat_on,
                heat_off,
                self.runtime,
                self.totaltime,
                time_left))
        except KeyError:
            pass

        # we don't actually spend time heating & cooling during
        # a simulation, so sleep.
        time.sleep(self.time_step / self.speedup_factor)


class RealOven(Oven):

    def __init__(self):
        self.board = RealBoard()
        self.output = Output()
        self.reset()

        # call parent init
        Oven.__init__(self)

        # 2026-10-09: arm the hardware watchdog. On a Pi freeze the kernel
        # reboots the machine within watchdog_timeout seconds; a clean stop
        # writes the magic-close byte first, so `systemctl stop` never
        # reboots. If we cannot arm it, self.watchdog stays None and
        # run_profile() refuses to start a firing (fail-closed).
        if getattr(config, "watchdog", False):
            from hw_watchdog import HWWatchdog
            self.watchdog = HWWatchdog(
                device=getattr(config, "watchdog_device", "/dev/watchdog0"),
                timeout=getattr(config, "watchdog_timeout", 60))
            try:
                self.watchdog.arm()
            except Exception as e:
                log.error("Could not arm hardware watchdog: %s "
                          "(watchdog_fail_closed=%s: firing will be "
                          "refused until this is fixed)" %
                          (e, getattr(config, "watchdog_fail_closed", True)))
                self.watchdog = None

        # start thread
        self.start()

    def reset(self):
        super().reset()
        self.output.cool(0)

    def heat_then_cool(self):
        pid = self.pid.compute(self.target,
                               self.board.temp_sensor.temperature() +
                               config.thermocouple_offset, datetime.datetime.now())

        heat_on = float(self.time_step * pid)
        heat_off = float(self.time_step * (1 - pid))

        # self.heat is for the front end to display if the heat is on
        self.heat = 0.0
        if heat_on > 0:
            self.heat = 1.0

        if heat_on:
            self.output.heat(heat_on)
        if heat_off:
            self.output.cool(heat_off)
        time_left = self.totaltime - self.runtime
        try:
            log.info("temp=%.2f, target=%.2f, error=%.2f, pid=%.2f, p=%.2f, i=%.2f, d=%.2f, heat_on=%.2f, heat_off=%.2f, run_time=%d, total_time=%d, time_left=%d" %
                (self.pid.pidstats['ispoint'],
                self.pid.pidstats['setpoint'],
                self.pid.pidstats['err'],
                self.pid.pidstats['pid'],
                self.pid.pidstats['p'],
                self.pid.pidstats['i'],
                self.pid.pidstats['d'],
                heat_on,
                heat_off,
                self.runtime,
                self.totaltime,
                time_left))
        except KeyError:
            pass

class Profile():
    '''A schedule as it will be fired.

    `data` is the composed run: the stored schedule plus the candle (for
    schedules marked "candle": true) and any extra peak-hold time. The stored
    schedule is kept in `body` so live hold changes can recompose it. See
    lib/holds.py and docs/candle-and-peak-holds.md.
    '''
    def __init__(self, json_data, candle_min=None, peak_extra_min=None):
        obj = json.loads(json_data)
        self.name = obj["name"]
        self.body = sorted(obj["data"])
        self.candle = bool(obj.get("candle"))
        if self.candle and self.body and self.body[0][0] != 0:
            raise holds.HoldError("a candle schedule's body must start at time 0")
        if candle_min is None:
            candle_min = getattr(config, 'candle_hold_min_default', 60)
        self.candle_hold_s = self._seconds(
            candle_min, getattr(config, 'candle_hold_max_min', 1440), 'candle')
        self.peak_extra_s = self._seconds(
            peak_extra_min or 0, getattr(config, 'peak_extra_max_min', 120), 'peak extra')
        self._compose()

    @staticmethod
    def _seconds(minutes, max_min, what):
        try:
            minutes = float(minutes)
        except (TypeError, ValueError):
            raise holds.HoldError("%s must be a number of minutes" % what)
        if not 0 <= minutes <= max_min:
            raise holds.HoldError("%s must be 0-%d min, not %s" % (what, max_min, minutes))
        return int(round(minutes * 60))

    def _compose(self):
        self.data, self._holds = holds.compose(
            self.body, self.candle, self.candle_hold_s if self.candle else 0,
            self.peak_extra_s,
            getattr(config, 'candle_start_temp', 25), getattr(config, 'candle_rate', 170))

    @property
    def holds(self):
        '''hold settings and positions in minutes / composed-run seconds'''
        return holds.report(self._holds)

    def phase(self, runtime):
        return holds.phase_at(self._holds, runtime)

    def extend_hold(self, which, add_min, runtime):
        '''Add `add_min` to the candle or peak hold of a running firing.
        Only the part of the run after `runtime` moves (D7).'''
        try:
            add_min = float(add_min)
        except (TypeError, ValueError):
            raise holds.HoldError("add_min must be a number of minutes")
        if add_min <= 0:
            raise holds.HoldError("add_min must be more than 0")
        if which == 'candle':
            c = self._holds['candle']
            if c is None:
                raise holds.HoldError("%s has no candle" % self.name)
            if runtime >= c['end_s']:
                raise holds.HoldError("the candle is already over")
            self.candle_hold_s = self._seconds(
                (self.candle_hold_s / 60) + add_min,
                getattr(config, 'candle_hold_max_min', 1440), 'candle')
        elif which == 'peak':
            p = self._holds['peak']
            if p is None:
                raise holds.HoldError("%s has no peak" % self.name)
            if runtime >= p['end_s']:
                raise holds.HoldError("the peak hold is already over")
            self.peak_extra_s = self._seconds(
                (self.peak_extra_s / 60) + add_min,
                getattr(config, 'peak_extra_max_min', 120), 'peak extra')
        else:
            raise holds.HoldError("unknown hold %r (candle or peak)" % (which,))
        self._compose()

    def set_hold(self, which, minutes, runtime):
        '''Set the candle hold (its whole length) or the top hold's extra
        minutes of a running firing to `minutes`, up or down (D7a).

        Only the part of the run after `runtime` moves. A value shorter than
        what has already been held ends that hold now; the schedule's own top
        hold is never cut (extra >= 0).'''
        if which == 'candle':
            c = self._holds['candle']
            if c is None:
                raise holds.HoldError("%s has no candle" % self.name)
            if runtime >= c['end_s']:
                raise holds.HoldError("the candle is already over")
            hold_s = self._seconds(
                minutes, getattr(config, 'candle_hold_max_min', 1440), 'candle')
            held_s = max(0, int(round(runtime - c['start_s'])))
            self.candle_hold_s = max(hold_s, held_s)
        elif which == 'peak':
            p = self._holds['peak']
            if p is None:
                raise holds.HoldError("%s has no peak" % self.name)
            if runtime >= p['end_s']:
                raise holds.HoldError("the peak hold is already over")
            extra_s = self._seconds(
                minutes, getattr(config, 'peak_extra_max_min', 120), 'peak extra')
            held_extra_s = int(round(runtime - (p['start_s'] + p['default_s'])))
            self.peak_extra_s = max(extra_s, held_extra_s, 0)
        else:
            raise holds.HoldError("unknown hold %r (candle or peak)" % (which,))
        self._compose()

    def end_candle(self, runtime):
        '''End the candle now: the firing proper starts at `runtime`.'''
        c = self._holds['candle']
        if c is None:
            raise holds.HoldError("%s has no candle" % self.name)
        if runtime >= c['end_s']:
            raise holds.HoldError("the candle is already over")
        self.candle_hold_s = max(0, int(round(runtime - c['start_s'])))
        self._compose()

    def get_duration(self):
        return max([t for (t, x) in self.data])

    #  x = (y-y1)(x2-x1)/(y2-y1) + x1
    @staticmethod
    def find_x_given_y_on_line_from_two_points(y, point1, point2):
        if point1[0] > point2[0]: return 0  # time2 before time1 makes no sense in kiln segment
        if point1[1] >= point2[1]: return 0 # Zero will crach. Negative temeporature slope, we don't want to seek a time.
        x = (y - point1[1]) * (point2[0] -point1[0] ) / (point2[1] - point1[1]) + point1[0]
        return x

    def find_next_time_from_temperature(self, temperature):
        time = 0 # The seek function will not do anything if this returns zero, no useful intersection was found
        for index, point2 in enumerate(self.data):
            if point2[1] >= temperature:
                if index > 0: #  Zero here would be before the first segment
                    if self.data[index - 1][1] <= temperature: # We have an intersection
                        time = self.find_x_given_y_on_line_from_two_points(temperature, self.data[index - 1], point2)
                        if time == 0:
                            if self.data[index - 1][1] == point2[1]: # It's a flat segment that matches the temperature
                                time = self.data[index - 1][0]
                                break

        return time

    def get_surrounding_points(self, time):
        if time > self.get_duration():
            return (None, None)

        prev_point = None
        next_point = None

        for i in range(len(self.data)):
            if time < self.data[i][0]:
                prev_point = self.data[i-1]
                next_point = self.data[i]
                break

        return (prev_point, next_point)

    def get_target_slope(self, time):
        '''degrees per second of the segment containing `time`
        (0 on a hold, and past the end of the profile)'''
        (prev_point, next_point) = self.get_surrounding_points(time)
        if prev_point is None or next_point is None:
            return 0.0
        return float(next_point[1] - prev_point[1]) / float(next_point[0] - prev_point[0])

    def get_target_temperature(self, time):
        if time > self.get_duration():
            return 0

        (prev_point, next_point) = self.get_surrounding_points(time)

        incl = float(next_point[1] - prev_point[1]) / float(next_point[0] - prev_point[0])
        temp = prev_point[1] + (time - prev_point[0]) * incl
        return temp


class PID():

    def __init__(self, ki=1, kp=1, kd=1):
        self.ki = ki
        self.kp = kp
        self.kd = kd
        self.lastNow = datetime.datetime.now()
        self.iterm = 0
        self.lastErr = 0
        self.lastSetpoint = None
        self.history = []  # (seconds, ispoint) inside the derivative window
        self.pidstats = {}

    def ki_for(self, setpoint):
        '''Integral constant for this setpoint.

        Below config.pid_low_temp_below the kiln's thermal lag is far longer
        than at the 260 C point the gains were Z-N tuned at (fitted from the
        2026-11-08 firing: ~3.5 min from a heat pulse to the thermocouple, at
        almost no heat loss), so the tuned integral time kp*ki ~ 200 s is
        shorter than the lag and the loop limit-cycles (+-4 C on a 1 C/min
        ramp, and a 120 C hold whose swing grew to +-3.5 C over 3 h on
        2026-11-05). config.pid_ki_low lengthens it there. The integral is
        stored in output units, so switching ki is bumpless.'''
        ki_low = getattr(config, 'pid_ki_low', None)
        below = getattr(config, 'pid_low_temp_below', None)
        if ki_low and below is not None and setpoint <= below:
            return ki_low
        return self.ki

    def derivative(self, setpoint, ispoint, now, timeDelta, error):
        '''d(error)/dt.

        With config.pid_derivative_window > 0 the measurement slope is a
        least-squares fit over that many seconds and the setpoint slope is
        exact, so a profile ramp still feeds forward through kd as before.
        The raw 2 s difference (window 0, the old behaviour) is dominated by
        the thermocouple's 0.25 C quantisation: one count is 0.125 C/s, which
        kd=275 turns into a 34% output kick every time the reading ticks.'''
        window = getattr(config, 'pid_derivative_window', 0)
        if not window:
            return (error - self.lastErr) / timeDelta

        t = time.mktime(now.timetuple()) + now.microsecond / 1e6
        self.history.append((t, ispoint))
        self.history = [(ht, hv) for (ht, hv) in self.history if t - ht <= window]

        pv_slope = 0.0
        n = len(self.history)
        if n >= 3:
            mt = sum(ht for ht, _ in self.history) / n
            mv = sum(hv for _, hv in self.history) / n
            var = sum((ht - mt) ** 2 for ht, _ in self.history)
            if var > 0:
                pv_slope = sum((ht - mt) * (hv - mv) for ht, hv in self.history) / var

        sp_slope = 0.0
        if self.lastSetpoint is not None and timeDelta > 0:
            step = setpoint - self.lastSetpoint
            # a jump (run start, seek, restart) is a discontinuity, not a ramp
            if abs(step) <= config.pid_control_window:
                sp_slope = step / timeDelta
        return sp_slope - pv_slope

    # FIX - this was using a really small window where the PID control
    # takes effect from -1 to 1. I changed this to various numbers and
    # settled on -50 to 50 and then divide by 50 at the end. This results
    # in a larger PID control window and much more accurate control...
    # instead of what used to be binary on/off control.
    def compute(self, setpoint, ispoint, now):
        timeDelta = (now - self.lastNow).total_seconds()

        window_size = 100

        error = float(setpoint - ispoint)

        # this removes the need for config.stop_integral_windup
        # it turns the controller into a binary on/off switch
        # any time it's outside the window defined by
        # config.pid_control_window
        icomp = 0
        output = 0
        out4logs = 0
        ki = self.ki_for(setpoint)
        # computed every step (not only inside the window) so the slope
        # history is warm when the kiln enters the control window
        dErr = self.derivative(setpoint, ispoint, now, timeDelta, error)
        if error < (-1 * config.pid_control_window):
            log.info("kiln outside pid control window, max cooling")
            output = 0
            # it is possible to set self.iterm=0 here and also below
            # but I dont think its needed
        elif error > (1 * config.pid_control_window):
            log.info("kiln outside pid control window, max heating")
            output = 1
            if config.throttle_below_temp and config.throttle_percent:
                if setpoint <= config.throttle_below_temp:
                    output = config.throttle_percent/100
                    log.info("max heating throttled at %d percent below %d degrees to prevent overshoot" % (config.throttle_percent,config.throttle_below_temp))
        else:
            icomp = (error * timeDelta * (1/ki))
            self.iterm += (error * timeDelta * (1/ki))
            # anti-windup: without this, a long sustained error (e.g. a
            # power-limited climb pinned at the edge of the control window)
            # winds self.iterm up far past the output range, and it then
            # takes far longer than the error itself to unwind, causing
            # overshoot/oscillation once setpoint is reached (observed:
            # iterm reached ~1750 vs a window of 100, sawtoothing a soak
            # for 2.5 hours after a long climb, 2026-07-25 firing)
            self.iterm = sorted([-1 * window_size, self.iterm, window_size])[1]
            output = self.kp * error + self.iterm + self.kd * dErr
            output = sorted([-1 * window_size, output, window_size])[1]
            out4logs = output
            output = float(output / window_size)
            
        self.lastErr = error
        self.lastSetpoint = setpoint
        self.lastNow = now

        # no active cooling
        if output < 0:
            output = 0

        self.pidstats = {
            'time': time.mktime(now.timetuple()),
            'timeDelta': timeDelta,
            'setpoint': setpoint,
            'ispoint': ispoint,
            'err': error,
            'errDelta': dErr,
            'p': self.kp * error,
            'i': self.iterm,
            'd': self.kd * dErr,
            'kp': self.kp,
            'ki': ki,
            'kd': self.kd,
            'pid': out4logs,
            'out': output,
        }

        return output
