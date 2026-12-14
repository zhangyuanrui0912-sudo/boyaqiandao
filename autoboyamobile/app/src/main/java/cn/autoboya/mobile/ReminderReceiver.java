package cn.autoboya.mobile;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

public final class ReminderReceiver extends BroadcastReceiver {
    public void onReceive(Context c,Intent i) {
        String key=i.getStringExtra("key"); if(key==null) return;
        Store s=new Store(c);
        if(s.flag("reminded_"+key,false)) return;
        s.put("reminded_"+key,true);
        long start=i.getLongExtra("start",0); if(start<=System.currentTimeMillis()) return;
        String title=key.endsWith(":early")?"签到窗口即将开放":"课程即将开始";
        Notices.emit(c,"reminder",title,i.getStringExtra("name")+" · "+Policy.format(start)+"\n请打开 App 检查登录和监测状态。提醒不保证签到成功。",i.getIntExtra("id",0));
    }
}
