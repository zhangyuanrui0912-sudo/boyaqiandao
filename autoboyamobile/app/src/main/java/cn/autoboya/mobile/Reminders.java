package cn.autoboya.mobile;

import android.app.AlarmManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.net.Uri;
import android.os.Build;
import java.util.HashSet;
import java.util.Set;
import org.json.JSONArray;
import org.json.JSONObject;

public final class Reminders {
    public static synchronized void schedule(Context c,String selected) {
        Store s=new Store(c); AlarmManager alarms=c.getSystemService(AlarmManager.class);
        JSONArray planned=new JSONArray();
        Set<String> active=new HashSet<>();
        long now=System.currentTimeMillis();
        try {
            JSONArray rows=new JSONArray(selected);
            for(int i=0;i<rows.length();i++) {
                JSONObject row=rows.getJSONObject(i); long start=Policy.time(row.optString("course_start"));
                if(start<=now) continue;
                int id=row.optInt("id"); String name=row.optString("name");
                plan(c,alarms,s,id,name,"class",start,Math.max(now+1000,Policy.reminder(start)),active,planned);
                JSONObject cfg=row.optJSONObject("sign_config");
                long signStart=cfg==null?0:Policy.time(cfg.optString("signStartDate"));
                if(signStart>now && signStart<Policy.reminder(start)) {
                    plan(c,alarms,s,id,name,"early",start,Math.max(now+1000,signStart-5*60_000L),active,planned);
                }
            }
            JSONArray previous=s.array("alarms");
            for(int i=0;i<previous.length();i++) {
                String key=previous.optString(i);
                if(!active.contains(key)) alarms.cancel(pending(c,key,"",0,0));
            }
            s.put("alarms",planned.toString());
        } catch(Exception e) { s.log("提醒安排异常："+e.getClass().getSimpleName()); }
    }
    private static void plan(Context c,AlarmManager alarms,Store s,int id,String name,String kind,long start,long trigger,Set<String> active,JSONArray planned) {
        String key=s.text("username","00000000")+":"+id+":"+start+":"+kind;
        if(s.flag("reminded_"+key,false)) return;
        active.add(key); planned.put(key);
        PendingIntent p=pending(c,key,name,id,start);
        try {
            boolean exact=Build.VERSION.SDK_INT<31 || alarms.canScheduleExactAlarms();
            s.put("exact_reminders",exact);
            if(exact) alarms.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP,trigger,p);
            else alarms.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP,trigger,p);
        } catch(SecurityException e) { alarms.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP,trigger,p); s.put("exact_reminders",false); }
    }
    private static PendingIntent pending(Context c,String key,String name,int id,long start) {
        Intent i=new Intent(c,ReminderReceiver.class).setData(Uri.parse("boyareminder://event/"+Uri.encode(key)))
                .putExtra("key",key).putExtra("name",name).putExtra("id",id).putExtra("start",start);
        return PendingIntent.getBroadcast(c,0,i,PendingIntent.FLAG_UPDATE_CURRENT|PendingIntent.FLAG_IMMUTABLE);
    }
    public static void restore(Context c) { schedule(c,new Store(c).text("selected","[]")); }
    private Reminders() {}
}
