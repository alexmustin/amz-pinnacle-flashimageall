#!/usr/bin/env python3

'''
   flashimage.py

   Copyright (c) 2013 - 2024 Amazon.com, Inc. or its affiliates. All Rights Reserved.

   PROPRIETARY/CONFIDENTIAL

   Use is subject to license terms.
'''

import sys

################################################################################
# check python version
if sys.version_info[0] >= 3:
    pass
else:
    print('*' * 80)
    print('Please install Python 3+ to run this script')
    print('*' * 80)
    exit(1)
################################################################################

import os
import os.path
import platform
import argparse
import logging
import time
import subprocess
import threading
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
import flashtools as tools
#
# Setup logging format
#
FORMAT = "%(levelname)7s %(asctime)s [%(filename)13s:%(lineno)4d] %(message)s"
DATEFMT = "%H:%M:%S"
logging.basicConfig(level=logging.INFO, format=FORMAT, datefmt=DATEFMT)

_logger = logging.getLogger('flashimage.py')

################################################################################

def parseOption(args = None):
    parser = argparse.ArgumentParser( \
        description = '''
ACOS device flasher, Python 3+ required
''',
        epilog = '''
environmental variables:
ANDROID_SERIAL      - The adb serial number to connect to. --aserial takes priority over this if given.
FASTBOOT_SERIAL     - The fastboot serial number to connect to. --fserial takes priority over this if given.
ANDROID_PRODUCT_OUT - The absolute path to the product out directory. --product-out takes priority over this if given.
FLASHIMAGE_EXTRA_ARGS - Extra arguments to pass to this program. If this
                      variable is set in the environment, the content is
                      split on whitespace boundaries and appended to the
                      end of the command line arguments list.
''',
        formatter_class = argparse.RawTextHelpFormatter)
    parser.add_argument('partition', nargs='*', default = ['all'],
                        help = 'partition to flash [default: all]')
    parser.add_argument('-d', '--debug', action = 'store_true', default = False,
                        help = 'debug mode, print more information while running')
    parser.add_argument('--skipdata', action='store_true', default = False,
                        help = '''
Omits flashing the data partition from the default
set. Ignored if any partition arguments are given.''')
    parser.add_argument('--aserial', default = None, help = '''
directs adb command to the device or emulator with the given
serial number or qualifier. Overrides ANDROID_SERIAL
environment variable.''')
    parser.add_argument('--fserial', default = None, help = '''
specify device fastboot serial number or path to device port.
Overrides FASTBOOT_SERIAL environment variable.''')
    parser.add_argument('--toolsdir', default = None, required = bool("Darwin" in platform.system()),
                        help = '''
The tools dir where to find adb and fastboot.
Path priority order:
    1. --toolsdir specified
    2. current directory
    3. $PATH''')
    parser.add_argument('--product-out', default = None, help = '''
The product out directory where to find images.
Path priority order:
    1. --product-out specified
    2. current directory
    3. $ANDROID_PRODUCT_OUT''')

    # ---- multi-device options ----
    parser.add_argument('--multi-jobs', type = int, default = 4, help = '''
Max number of devices flashed at the same time when
several devices are connected [default: 4].
Use 1 to flash devices one after another.''')
    parser.add_argument('--multi-filter', default = 'pinnacle', help = '''
Only flash devices whose product/device name contains this
text (case-insensitive) [default: pinnacle]. Use "" for all.''')
    parser.add_argument('--multi-logdir', default = None, help = '''
Folder for per-device logs [default: ./flash_logs_<timestamp>]''')
    parser.add_argument('--multi-wait', type = int, default = 90, help = '''
Seconds to wait for adb devices to show up in fastboot [default: 90]''')
    parser.add_argument('--single-device', action = 'store_true', default = False,
                        help = 'disable multi-device detection (internal/manual use)')
    parser.add_argument('--no-pause', action = 'store_true', default = False,
                        help = 'do not wait for Enter at the end on Windows')

    if flashaddon.addArgument:
        flashaddon.addArgument(parser)

    return parser.parse_args(args)

def printTitle(msg):
    print('')
    print(''.center(80, '='))
    print(msg.center(80))
    print(''.center(80, '-'))


def checkSerialNumber(opts):
    # check environment vars
    if opts.aserial:
        tools.ANDROID_SERIAL = opts.aserial
    else:
        tools.ANDROID_SERIAL = os.getenv('ANDROID_SERIAL', None)

    if opts.fserial:
        tools.FASTBOOT_SERIAL = opts.fserial
    else:
        tools.FASTBOOT_SERIAL = os.getenv('FASTBOOT_SERIAL', None)

    if opts.product_out:
        tools.ANDROID_PRODUCT_OUT = opts.product_out

    # since fastboot retrieves the ANDROID_SERIAL,
    # unsets it to prevent errors caused by different
    # android serial number and fastboot serial number.
    # converts both the serial numbers to -s options
    if os.getenv('ANDROID_SERIAL'):
        os.unsetenv('ANDROID_SERIAL')
    if os.getenv('FASTBOOT_SERIAL'):
        os.unsetenv('FASTBOOT_SERIAL')

    if hasattr(flashaddon, 'checkSerialNumber') and callable(getattr(flashaddon, 'checkSerialNumber')):
        flashaddon.checkSerialNumber()

    if (not tools.ANDROID_SERIAL) and (not tools.FASTBOOT_SERIAL):
        rc, out = tools.adbCmd(['start-server'])
        if not rc == 0:
            print('Adb server can not be started!')
            exit(1)
        if hasattr(flashaddon, 'preAdbCmd') and callable(getattr(flashaddon, 'preAdbCmd')):
            flashaddon.preAdbCmd()
        _, out = tools.adbCmd(['get-serialno'])
        if not out or 'unknown' in out:
            out = tools.fastbootGetSerial()
        if not out:
            print('Cannot get device serial!')
            exit(1)
        if 'unknown' in out:
            print('No device or more than one device/emulator connected, please specify the serial number!')
            exit(1)
        tools.ANDROID_SERIAL = out.strip()

    # Use android serial as fastboot serial if tools.FASTBOOT_SERIAL is not specified
    #if not tools.FASTBOOT_SERIAL:
    #    tools.FASTBOOT_SERIAL = tools.ANDROID_SERIAL

def fastbootDeviceCheck(timeout=10):
    found = 0
    rcode, output = tools.fastbootCmd(['devices'])
    if rcode == 0 and len(output) != 0:
        for s in output.split():
            if tools.FASTBOOT_SERIAL and tools.FASTBOOT_SERIAL in s:
                print('Found the device specified in fastboot mode : ', s)
                found = 1
                break
    return found


def fastbootWait(timeout=90):
    if hasattr(flashaddon, 'fastbootWaitCustom') and callable(getattr(flashaddon, 'fastbootWaitCustom')):
        return flashaddon.fastbootWaitCustom(timeout)
    else:
        return tools.fastbootWait(timeout)


################################################################################
# Multi-device support
#
# When no serial is specified and more than one device is connected, this
# script becomes an orchestrator: it reboots all adb devices to the bootloader
# (like unlocker.sh), lists every fastboot device, then re-launches itself once
# per device with --fserial <serial> --single-device. Each child is a separate
# process, so the per-device globals in flashtools/flashaddon never collide.
################################################################################

def _withSerial(fserial, func, *args):
    """Run a flashtools call against a specific fastboot serial."""
    saved = tools.FASTBOOT_SERIAL
    tools.FASTBOOT_SERIAL = fserial
    try:
        return func(*args)
    finally:
        tools.FASTBOOT_SERIAL = saved


def listAdbDevices():
    """Returns {serial: 'product device model text'} for adb devices in 'device' state."""
    devs = {}
    tools.adbCmd(['start-server'])
    rc, out = tools.adbCmd(['devices', '-l'])
    if rc != 0 or not out:
        return devs
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == 'device':
            devs[parts[0]] = ' '.join(parts[2:]).lower()
    return devs


def listFastbootDevices():
    devs = []
    rc, out = tools.fastbootCmd(['devices'])
    if rc != 0 or not out:
        return devs
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] in ('fastboot', 'bootloader'):
            devs.append(parts[0])
    return devs


def fastbootProduct(serial):
    try:
        v = _withSerial(serial, tools.fastbootGetvar, 'product')
        return (v or '').strip().lower()
    except Exception:
        return ''


def _matches(text, filt):
    return (not filt) or (filt.lower() in (text or '').lower())


def detectDevices(opts):
    """Returns (adb_devs dict, fastboot_devs list) after filtering."""
    filt = opts.multi_filter
    adb = {s: d for s, d in listAdbDevices().items() if _matches(d, filt)}
    fb = []
    for s in listFastbootDevices():
        p = fastbootProduct(s)
        if _matches(p, filt):
            fb.append(s)
        else:
            print('Skipping fastboot device %s (product "%s" does not match "%s")' % (s, p, filt))
    return adb, fb


def _childEnv():
    env = os.environ.copy()
    env.pop('ANDROID_SERIAL', None)
    env.pop('FASTBOOT_SERIAL', None)
    env.pop('FLASHIMAGE_EXTRA_ARGS', None)   # already merged into argv below
    return env


def _flashOne(serial, argv, logdir, printLock):
    cmd = [sys.executable, os.path.abspath(__file__)] + argv + \
          ['--fserial', serial, '--single-device', '--no-pause']
    logPath = os.path.join(logdir, 'flash_%s.log' % re.sub(r'[^\w.-]', '_', serial))
    start = time.time()
    with open(logPath, 'w') as log:
        log.write('CMD: %s\n' % ' '.join(cmd))
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=_childEnv(),
                                universal_newlines=True, bufsize=1)
        for line in proc.stdout:
            log.write(line)
            log.flush()
            with printLock:
                print('[%s] %s' % (serial, line.rstrip()))
        rc = proc.wait()
    return serial, rc, time.time() - start, logPath


def runMultiDevice(opts, argv, adbDevs, fbDevs):
    printTitle('Multi-device mode')

    # 1. Reboot all adb devices to the bootloader (same idea as unlocker.sh)
    for s, desc in adbDevs.items():
        print('Rebooting adb device %s (%s) to bootloader' % (s, desc))
        saved = tools.ANDROID_SERIAL
        tools.ANDROID_SERIAL = s
        try:
            if hasattr(flashaddon, 'preAdbCmd') and callable(getattr(flashaddon, 'preAdbCmd')):
                flashaddon.preAdbCmd()
            tools.adbCmd(['reboot', 'bootloader'])
        finally:
            tools.ANDROID_SERIAL = saved

    # 2. Wait for the expected number of devices to appear in fastboot
    expected = set(fbDevs) | set(adbDevs.keys())
    deadline = time.time() + opts.multi_wait
    targets = list(fbDevs)
    if adbDevs:
        print('Waiting up to %ds for %d device(s) in fastboot...' % (opts.multi_wait, len(expected)))
        while time.time() < deadline:
            time.sleep(3)
            _, targets = detectDevices(opts)
            if len(targets) >= len(expected):
                break
    if len(targets) < len(expected):
        print('WARNING: expected %d device(s) but only %d are in fastboot: %s'
              % (len(expected), len(targets), ', '.join(targets)))
    if not targets:
        _logger.error('No matching devices in fastboot, exit')
        exit(1)

    # 3. Flash every device in its own process
    logdir = opts.multi_logdir or os.path.abspath('flash_logs_%s' % time.strftime('%Y%m%d_%H%M%S'))
    os.makedirs(logdir, exist_ok=True)
    jobs = max(1, opts.multi_jobs)
    printTitle('Flashing %d device(s), %d at a time' % (len(targets), jobs))
    for s in targets:
        print('  -', s)
    print('Logs: %s' % logdir)

    printLock = threading.Lock()
    results = []
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(_flashOne, s, argv, logdir, printLock) for s in targets]
        for f in as_completed(futures):
            try:
                results.append(f.result())
            except Exception as e:
                results.append(('?', -1, 0, str(e)))

    # 4. Summary
    printTitle('Summary')
    failed = 0
    for serial, rc, secs, logPath in sorted(results):
        status = 'PASS' if rc == 0 else 'FAIL (rc=%s)' % rc
        failed += (rc != 0)
        print('%-24s %-14s %6.0fs  %s' % (serial, status, secs, logPath))
    print('')
    print('%d passed, %d failed' % (len(results) - failed, failed))

    if 'Windows' in platform.system() and not opts.no_pause:
        printTitle('Done, press enter to exit!')
        input()
    exit(1 if failed else 0)


if __name__ == '__main__':
    ANDROID_PRODUCT_OUT = os.getenv('ANDROID_PRODUCT_OUT', None)
    if ANDROID_PRODUCT_OUT is not None:
        sys.path.append(ANDROID_PRODUCT_OUT)
    try:
        import flashaddon
        if not flashaddon.isValid:
            raise Exception('Missing function: isValid')
        if not flashaddon.getImageList:
            raise Exception('Missing function: getImageList')
        if not flashaddon.getFlashProcedure:
            raise Exception('Missing function: getFlashProcedure')
    except ImportError as e:
        _logger.error('ImportError')
        _logger.error(str(e))
        exit(1)
    except Exception as e:
        _logger.error('import flashaddon failed')
        _logger.error(str(e))
        exit(1)

    overrideArgs = os.getenv('FLASHIMAGE_EXTRA_ARGS', None)
    if overrideArgs:
        opts = parseOption(sys.argv[1:] + overrideArgs.split())
    else:
        opts = parseOption()
    if opts.debug:
        for tmp in ['flashimage.py', 'flashtools.py', 'flashaddon.py']:
            logging.getLogger(tmp).setLevel(logging.DEBUG)
    _logger.debug('opts: %s' % str(opts))

    # ---- multi-device detection ----
    # Only when no serial was given via args/env and not already a child process.
    if (not opts.single_device and not opts.aserial and not opts.fserial
            and not os.getenv('ANDROID_SERIAL') and not os.getenv('FASTBOOT_SERIAL')):
        try:
            tools.checkToolsPath(opts.toolsdir)
        except Exception as e:
            _logger.error('Cannot find required tools')
            print(e)
            exit(1)
        adbDevs, fbDevs = detectDevices(opts)
        total = len(set(adbDevs) | set(fbDevs))
        print('Detected %d matching device(s): adb=%s fastboot=%s'
              % (total, list(adbDevs), fbDevs))
        if total > 1:
            childArgv = sys.argv[1:] + (overrideArgs.split() if overrideArgs else [])
            runMultiDevice(opts, childArgv, adbDevs, fbDevs)
        elif total == 1:
            # pin the single device so nothing else gets flashed by accident
            if fbDevs:
                opts.fserial = fbDevs[0]
            else:
                opts.aserial = list(adbDevs)[0]

    # If a product has companion SoC(s) and any of its companion SoC(s) need to be
    # flashed before the Master SoC, flashMultiSocBeforeMasterSoc() can be implemented
    # in that product's flashaddon.py to flash those SoC(s).  The implementation of
    # flashMultiSocBeforeMasterSoc() should:
    # 1. Add and process additional required arguments for flashing companion SOC(s).
    # 2. Detect and flash companion SOC(s) in the correct order required by the system.
    if hasattr(flashaddon, 'flashMultiSocBeforeMasterSoc') and callable(getattr(flashaddon, 'flashMultiSocBeforeMasterSoc')):
        if not flashaddon.flashMultiSocBeforeMasterSoc(opts):
            _logger.error('An exit condition encountered while flashing other SoC(s), exit')
            exit(1)

    printTitle('Running flasher on %s' % platform.platform())

    # check flash tools
    try:
        tools.checkToolsPath(opts.toolsdir)
    except Exception as e:
        _logger.error('Cannot find required tools')
        print(e)
        exit(1)

    checkSerialNumber(opts);

    printTitle('Final execution vars')
    print('ANDROID_SERIAL      :', tools.ANDROID_SERIAL)
    print('FASTBOOT_SERIAL     :', tools.FASTBOOT_SERIAL)
    print('ANDROID_PRODUCT_OUT :', tools.ANDROID_PRODUCT_OUT)

    # add checking before rebooting to fastboot mode.
    # if we have the specified device ready in fastboot mode,
    # we do not need to call "adb reboot-bootloader".
    found = fastbootDeviceCheck()
    if found == 0:
        # enter fastboot mode
        printTitle('Rebooting to fastboot mode')
        count = 0
        #Try 3 times to enter fastboot mode.
        #TODO: remove this once fox fixes DEE-27311.
        while (count < 3):
            if not hasattr(flashaddon, 'fastbootWaitCustom'):
                if hasattr(flashaddon, 'preAdbCmd') and callable(getattr(flashaddon, 'preAdbCmd')):
                    flashaddon.preAdbCmd()
                rc, out = tools.adbCmd(['reboot', 'bootloader'])
            else:
                rc = 0
            if rc == 0:
                print('Checking device for fastboot...')
                time.sleep(3)
                if count == 0:
                    rcn = fastbootWait()
                else:
                    rcn = fastbootWait(10)
                if rcn != 0:
                    print('Device in fastboot, continuing..')
                    break
                else:
                    print('Device not in fastboot, retrying')
            else:
                # waiting for registering bootloader environment variables
                fastbootWait()
                break
            count = count + 1
    #TODO: remove unnecessary fastboot command once DEE-158800 is resolved
    tools.fastbootGetvar('product')
    # detect device type
    varDict = {}
    for v in ['product', 'version', 'serialno', 'cpurev', 'secure',
              'downloadsize', 'max-download-size', 'revision',
              'emmc_size', 'emmc_mid', 'device_sn', 'production', 'fastboot_locked']:
        varDict[v] = tools.fastbootGetvar(v)
    printTitle('fastboot variables')
    for k,v in varDict.items():
        if v:
            print('%s = %s' % (k, v))

    # verify device type
    printTitle('Verifying device type')
    if not flashaddon.isValid(opts, varDict):
        _logger.error('unsupported device type, exit')
        tools.fastbootCmd(['reboot'])
        exit(1)

    # retrieve image list from addon
    _imageList = flashaddon.getImageList(opts, varDict)

    # check image path (verify the expected images exist)
    try:
        tools.checkProductPath(opts.product_out, _imageList)
        try:
            if opts.checkmd5:
                md5CheckList = flashaddon.getCheckList()
                tools.checkMd5(md5CheckList)
        except AttributeError as e:
            # product that didn't define checkmd5 will raise this error.
            # and it must be ignore.
            pass
    except Exception as e:
        print(e)
        exit(1)

    # preflash processing
    if flashaddon.preFlash:
        if 0 != flashaddon.preFlash(opts):
            _logger.error('preFlash failed, exit')
            tools.fastbootCmd(['reboot'])
            exit(1)

    # retrieve flash procedure
    procs = flashaddon.getFlashProcedure(opts, varDict)

    # do flashing
    printTitle('Flashing')
    for p in procs:
        print('[running] fastboot', ' '.join(p[1]))
        if p[1][0] == 'flash':
            # Example of device with A/B flashing: fastboot flash --slot a product product.img
            if p[1][1] == '--slot':
                p[1][4] = tools.checkImage(p[1][4])
                flashSlot = "_" + p[1][2]
            else:
                p[1][2] = tools.checkImage(p[1][2])
                flashSlot = None

            if 0 != tools.checkPartitionSize(p[1], flashSlot) and p[0] is not None:
                print('[FAIL] fastboot %s' % ' '.join(p[1]))
                print('[FAIL] exit !')
                if 1 == fastbootDeviceCheck():
                    tools.fastbootCmd(['reboot'])
                exit(1)

        if hasattr(flashaddon, 'flashWithRetry') and callable(getattr(flashaddon, 'flashWithRetry')):
            rc = flashaddon.flashWithRetry(p[0], p[1])
            if 0 != rc:
                print('[FAIL] exit !')
                if 1 == fastbootDeviceCheck():
                    tools.fastbootCmd(['reboot'])
                exit(1)
        else:
            rc, out = tools.fastbootCmd(p[1])
            if p[0] is not None and p[0] != rc:
                print('[FAIL] fastboot %s' % ' '.join(p[1]))
                print('[FAIL] returncode = %d (expected %d), output = %s' % (rc, p[0], out))
                print('[FAIL] exit !')
                if 1 == fastbootDeviceCheck():
                    tools.fastbootCmd(['reboot'])
                exit(1)

        print('[OKAY]')
        if p[1][0] == 'reboot-bootloader':
            fastbootWait()

    # postflash processing
    if flashaddon.postFlash:
        if 0 != flashaddon.postFlash(opts):
            _logger.error('postFlash failed, exit')
            if 1 == fastbootDeviceCheck():
                tools.fastbootCmd(['reboot'])
            exit(1)

    time.sleep(2)
    tools.fastbootCmd(['erase', 'userdata'])
    tools.fastbootCmd(['erase', 'cache'])

    print('Locking Device')
    tools.fastbootCmd(['oem', 'relock'])
    time.sleep(2)

    tools.fastbootCmd(['reboot'])

    if 'Windows' in platform.system() and not opts.no_pause:
        printTitle('Success, press enter to exit!')
        input()
    else:
        printTitle('Success')

    # If a product has companion SoC(s) and any of its companion SoC(s) need to be
    # flashed after the Master SoC, flashMultiSocAfterMasterSoc() can be implemented
    # in that product's flashaddon.py to flash those SoC(s).  The implementation of
    # flashMultiSocAfterMasterSoc() should:
    # 1. Add and process additional required arguments for flashing companion SOC(s).
    # 2. Detect and flash companion SOC(s) in the correct order required by the system.
    if hasattr(flashaddon, 'flashMultiSocAfterMasterSoc') and callable(getattr(flashaddon, 'flashMultiSocAfterMasterSoc')):
        if not flashaddon.flashMultiSocAfterMasterSoc(opts):
            _logger.error('An exit condition encountered while flashing other SoC(s), exit')
            exit(1)
