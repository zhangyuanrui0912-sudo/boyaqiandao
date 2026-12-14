package cn.autoboya.mobile;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

public final class RestoreReceiver extends BroadcastReceiver {
    public void onReceive(Context c,Intent i) {
        Reminders.restore(c);
        if(new Store(c).flag("monitor_enabled",false))
            Notices.emit(c,"attention","请打开博雅助手恢复监测","已重新安排本地提醒；后台循环需打开 App 后确认启动。",0);
    }
}
