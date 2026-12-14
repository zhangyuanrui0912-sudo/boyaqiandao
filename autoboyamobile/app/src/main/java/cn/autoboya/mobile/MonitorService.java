package cn.autoboya.mobile;

import android.app.Service;
import android.app.NotificationManager;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.RejectedExecutionException;
import org.json.JSONObject;

public final class MonitorService extends Service {
    private ScheduledExecutorService executor;
    private PowerManager.WakeLock wake;
    public static volatile boolean running=false;
    public int onStartCommand(Intent i,int flags,int id) {
        Store s=new Store(this);
        if(i!=null && "STOP".equals(i.getAction())) { s.put("monitor_enabled",false); stopSelf(); return START_NOT_STICKY; }
        if(!s.flag("monitor_enabled",false)) { stopSelf(); return START_NOT_STICKY; }
        Notices.channels(this);
        if(Build.VERSION.SDK_INT>=34) startForeground(1,Notices.running(this),ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
        else startForeground(1,Notices.running(this));
        if(executor==null) {
            running=true;
            wake=getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK,"AutoBoyaMobile:Monitor");
            wake.acquire(); // Explicit user-started monitoring; UI discloses battery cost.
            executor=Executors.newSingleThreadScheduledExecutor();
            executor.execute(()->runLoop(s));
            s.log("启动循环监测；报名开关不影响签到/签退");
        }
        return START_STICKY;
    }
    private void runLoop(Store s) {
        if(!s.flag("monitor_enabled",false)) { stopSelf(); return; }
        s.put("loop_at",System.currentTimeMillis());
        long delay=60000;
        long nextAt=0;
        try {
            JSONObject result=Engine.call(this,"pulse",null);
            delay=Math.max(1,Math.min(60000,result.optLong("next_delay_ms",60000)));
            nextAt=result.optLong("next_wake_at_ms",0);
        } catch(Exception e) { s.log("监测异常："+e.getClass().getSimpleName()); }
        if(!s.flag("monitor_enabled",false)) { stopSelf(); return; }
        getSystemService(NotificationManager.class).notify(1,Notices.running(this));
        if(nextAt>0)delay=Math.max(1,Math.min(60000,nextAt-System.currentTimeMillis()));
        try {
            if(executor!=null&&!executor.isShutdown()) executor.schedule(()->runLoop(s),delay,TimeUnit.MILLISECONDS);
        } catch(RejectedExecutionException ignored) { /* Service was stopped. */ }
    }
    public void onDestroy() {
        running=false;
        if(executor!=null) executor.shutdownNow();
        if(wake!=null && wake.isHeld()) wake.release();
        stopForeground(STOP_FOREGROUND_REMOVE);
        new Store(this).log("监测服务已停止");
        super.onDestroy();
    }
    public IBinder onBind(Intent i) { return null; }
}
