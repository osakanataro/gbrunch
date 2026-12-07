#!/usr/bin/env python3
"""Test gbrunch_pwrbtn_wake.ko on the stock GKI kernel in QEMU (q35: the ACPI power button is LNXPWRBN).
Usage: run-qemu.py KERNEL(stock bzImage) gbrunch_pwrbtn_wake.ko ACK-SOURCE-DIR
The host presses the power button (monitor system_powerdown) when the guest asks for it: in cycle C
once the kernel waits in pm_test=devices with the devices suspended, and once more while awake (D).
Pass: A wakeup>=1 (stock behaviour reproduced), B and B2 wakeup=0, C wakeup+power>=1, D power>=1.
"""
import os,re,socket,subprocess,sys,tempfile,time
kernel,ko,src=map(os.path.realpath,sys.argv[1:4])
here=os.path.dirname(os.path.realpath(__file__));w=tempfile.mkdtemp()
subprocess.run(['gcc','-O2','-static','-o',w+'/init',here+'/init.c'],check=True)
subprocess.run(['gcc','-O2','-o',w+'/gen_init_cpio',src+'/usr/gen_init_cpio.c'],check=True)
open(w+'/list','w').write('dir /dev 0755 0 0\ndir /sys 0755 0 0\ndir /proc 0755 0 0\n'
    'nod /dev/console 0600 0 0 c 5 1\nnod /dev/ttyS0 0600 0 0 c 4 64\n'
    'file /init %s/init 0755 0 0\nfile /gbrunch_pwrbtn_wake.ko %s 0644 0 0\n'%(w,ko))
cpio=subprocess.run([w+'/gen_init_cpio',w+'/list'],check=True,capture_output=True).stdout
open(w+'/initrd','wb').write(cpio)
mon=w+'/mon'
q=subprocess.Popen(['qemu-system-x86_64','-machine','q35','-accel','tcg','-cpu','Skylake-Client','-m','1024','-smp','2',
    '-display','none','-no-reboot','-serial','stdio','-monitor','unix:%s,server,nowait'%mon,'-kernel',kernel,'-initrd',w+'/initrd',
    '-append','console=ttyS0,115200 8250.nr_uarts=4 rdinit=/init loglevel=7 panic=-1'],
    stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,errors='replace')
def press(tag):
    s=socket.socket(socket.AF_UNIX);s.connect(mon);s.sendall(b'system_powerdown\n');time.sleep(0.3);s.close()
    print('host: pressed power button (%s)'%tag,flush=True)
res={};cyc=None;deadline=time.time()+900
for line in q.stdout:
    line=line.rstrip()
    if re.search(r'init:|gbrunch_pwrbtn|suspend debug|PM: suspend|ACPI: button',line):print(line,flush=True)
    m=re.search(r'init: CYCLE (\w+) press=(\d)',line)
    if m:cyc=m.groups()
    if cyc and cyc[1]=='1' and 'suspend debug: Waiting' in line:press('C');cyc=None
    if 'init: PRESS-AWAKE' in line:time.sleep(1);press('D')
    m=re.search(r'init: RESULT (\w+) wakeup=(\d+) power=(\d+)',line)
    if m:res[m.group(1)]=(int(m.group(2)),int(m.group(3)))
    if 'init: DONE' in line or time.time()>deadline:break
q.wait(timeout=60) if q.poll() is None and not time.sleep(5) else None
if q.poll() is None:q.kill()
ok=(res.get('A',(0,0))[0]>=1 and res.get('B')==(0,0) and res.get('B2')==(0,0) and sum(res.get('C',(0,0)))>=1
    and res.get('D',(0,0))[1]>=1)
print('results',res);print('pwrbtn_wake_test','PASSED' if ok else 'FAILED');sys.exit(0 if ok else 1)
