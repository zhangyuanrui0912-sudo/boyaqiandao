package cn.autoboya.mobile;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.os.Build;

public final class Notices {
    public static void channels(Context c) {
        NotificationManager m=c.getSystemService(NotificationManager.class);
        m.createNotificationChannel(new NotificationChannel("monitor","运行状态",NotificationManager.IMPORTANCE_LOW));
        m.createNotificationChannel(new NotificationChannel("discovery","新课程预告",NotificationManager.IMPORTANCE_DEFAULT));
        m.createNotificationChannel(new NotificationChannel("reminder","开课与签到提醒",NotificationManager.IMPORTANCE_HIGH));
        m.createNotificationChannel(new NotificationChannel("attention","需要处理",NotificationManager.IMPORTANCE_HIGH));
        m.createNotificationChannel(new NotificationChannel("result","操作结果",NotificationManager.IMPORTANCE_DEFAULT));
    }
    public static PendingIntent open(Context c,int id,String page) {
        Intent i=new Intent(c,MainActivity.class).putExtra("course_id",id).putExtra("page",page);
        i.addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP|Intent.FLAG_ACTIVITY_CLEAR_TOP);
        return PendingIntent.getActivity(c,Math.abs((page+id).hashCode()),i,PendingIntent.FLAG_UPDATE_CURRENT|PendingIntent.FLAG_IMMUTABLE);
    }
    public static Notification running(Context c) {
        Store s=new Store(c);
        String text="签到监测开启 · 自动报名"+(s.flag("auto_select",true)?"开启":"暂停");
        if(s.flag("auth_needed",false)) text="需要重新登录，当前无法完成请求";
        Intent stop=new Intent(c,MonitorService.class).setAction("STOP");
        PendingIntent p=PendingIntent.getService(c,91,stop,PendingIntent.FLAG_UPDATE_CURRENT|PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Builder(c,"monitor").setSmallIcon(R.drawable.ic_boya).setContentTitle("博雅助手 · 监测服务")
                .setContentText(text).setOngoing(true).setContentIntent(open(c,0,"home"))
                .addAction(new Notification.Action.Builder(null,"停止全部监测",p).build()).build();
    }
    public static void emit(Context c,String kind,String title,String message,int id) {
        channels(c);
        boolean auth="auth".equals(kind);
        PendingIntent target=auth
                ? PendingIntent.getActivity(c,92,new Intent(c,LoginActivity.class),PendingIntent.FLAG_UPDATE_CURRENT|PendingIntent.FLAG_IMMUTABLE)
                : open(c,id,"discovery".equals(kind)?"courses":"attention".equals(kind)?"settings":"selected");
        try {
            Notification n=new Notification.Builder(c,auth?"attention":kind).setSmallIcon(R.drawable.ic_boya).setContentTitle(title)
                    .setContentText(message).setStyle(new Notification.BigTextStyle().bigText(message))
                    .setAutoCancel(true).setContentIntent(target).build();
            c.getSystemService(NotificationManager.class).notify(Math.abs((kind+":"+id).hashCode()),n);
        } catch(SecurityException ignored) { new Store(c).put("notification_warning",true); }
    }
    private Notices() {}
}
