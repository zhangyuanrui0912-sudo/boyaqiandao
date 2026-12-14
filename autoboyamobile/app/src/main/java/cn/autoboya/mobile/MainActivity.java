package cn.autoboya.mobile;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.AlarmManager;
import android.app.NotificationManager;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.provider.Settings;
import android.text.Editable;
import android.text.TextWatcher;
import android.view.Gravity;
import android.view.View;
import android.view.WindowInsets;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.HorizontalScrollView;
import android.widget.ScrollView;
import android.widget.Switch;
import android.widget.TextView;
import java.util.HashSet;
import java.util.Set;
import java.util.TreeSet;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import org.json.JSONArray;
import org.json.JSONObject;

public final class MainActivity extends Activity {
    static final int GREEN=Color.rgb(23,107,91), INK=Color.rgb(24,44,41), MUTED=Color.rgb(94,111,107), BG=Color.rgb(243,246,245);
    private Store store;
    private LinearLayout root,body,courseList;
    private String page="home",filter="all",query="",categoryFilter="";
    private String displayedStatistics="";
    private String displayedSelected="";
    private ScrollView contentScroll;
    private final Handler handler=new Handler();
    private final ExecutorService work=Executors.newSingleThreadExecutor();
    private boolean busy=false;
    private final Runnable repaint=new Runnable() { public void run() {
        if("home".equals(page)) render();
        else if("courses".equals(page)) fillCourses();
        else if("selected".equals(page)&&(!displayedStatistics.equals(store.text("category_statistics","{}"))||!displayedSelected.equals(store.text("selected","[]")))) {
            int y=contentScroll==null?0:contentScroll.getScrollY(); render(); contentScroll.post(()->contentScroll.scrollTo(0,y));
        }
        handler.postDelayed(this,4000);
    } };

    public void onCreate(Bundle b) {
        super.onCreate(b); store=new Store(this); Notices.channels(this);
        if(getIntent().getStringExtra("page")!=null) page=getIntent().getStringExtra("page");
        render();
    }
    public void onNewIntent(Intent i) {
        super.onNewIntent(i); setIntent(i); page=i.getStringExtra("page")==null?"home":i.getStringExtra("page"); render();
        int id=i.getIntExtra("course_id",0); if(id>0) showById(id);
    }
    public void onResume() { super.onResume(); Reminders.restore(this); render(); handler.postDelayed(repaint,4000); work.execute(()->{Engine.call(this,"snapshot",null);runOnUiThread(()->{if(!isFinishing()&&!isDestroyed())render();});}); }
    public void onPause() { handler.removeCallbacks(repaint); super.onPause(); }
    public void onDestroy() { handler.removeCallbacksAndMessages(null); work.shutdown(); super.onDestroy(); }
    int dp(float v) { return (int)(v*getResources().getDisplayMetrics().density+.5f); }
    TextView text(String value,int size,int color,boolean bold) {
        TextView t=new TextView(this); t.setText(value); t.setTextSize(size); t.setTextColor(color);
        t.setLineSpacing(dp(3),1); if(bold)t.setTypeface(Typeface.DEFAULT,Typeface.BOLD); return t;
    }
    GradientDrawable background(int color,int radius) { GradientDrawable d=new GradientDrawable(); d.setColor(color); d.setCornerRadius(dp(radius)); return d; }
    LinearLayout column() { LinearLayout l=new LinearLayout(this); l.setOrientation(LinearLayout.VERTICAL); return l; }
    LinearLayout card(String heading) {
        LinearLayout c=column(); c.setPadding(dp(17),dp(16),dp(17),dp(16)); c.setBackground(background(Color.WHITE,18)); c.setElevation(dp(1));
        LinearLayout.LayoutParams p=new LinearLayout.LayoutParams(-1,-2); p.bottomMargin=dp(12); body.addView(c,p);
        if(heading!=null)c.addView(text(heading,17,INK,true)); return c;
    }
    void line(LinearLayout l,String value) { TextView t=text(value,14,MUTED,false); t.setPadding(0,dp(8),0,dp(3)); l.addView(t); }
    Button button(String label,boolean primary,Runnable action) {
        Button b=new Button(this); b.setText(label); b.setAllCaps(false); b.setTextSize(13); b.setMinHeight(dp(46));
        b.setTextColor(primary?Color.WHITE:GREEN); b.setBackgroundTintList(ColorStateList.valueOf(primary?GREEN:Color.rgb(232,243,239)));
        b.setOnClickListener(v->action.run()); return b;
    }
    void buttons(LinearLayout parent,String[] names,Runnable[] actions) {
        LinearLayout row=new LinearLayout(this); row.setPadding(0,dp(8),0,0);
        for(int i=0;i<names.length;i++) {
            LinearLayout.LayoutParams p=new LinearLayout.LayoutParams(0,-2,1); if(i>0)p.leftMargin=dp(5);
            row.addView(button(names[i],i==0,actions[i]),p);
        } parent.addView(row);
    }
    void render() {
        root=column(); root.setBackgroundColor(BG); root.setPadding(dp(18),0,dp(18),0);
        if(Build.VERSION.SDK_INT>=30) root.setOnApplyWindowInsetsListener((v,insets)-> {
            android.graphics.Insets bars=insets.getInsets(WindowInsets.Type.systemBars());
            v.setPadding(dp(18)+bars.left,bars.top,dp(18)+bars.right,bars.bottom); return insets;
        }); else root.setFitsSystemWindows(true);
        LinearLayout header=new LinearLayout(this); header.setGravity(Gravity.CENTER_VERTICAL); header.setPadding(0,dp(18),0,dp(15));
        LinearLayout title=column(); title.addView(text("博雅助手",26,INK,true)); 
        header.addView(title,new LinearLayout.LayoutParams(0,-2,1)); header.addView(text(store.text("username","00000000"),13,GREEN,true)); root.addView(header);
        ScrollView scroll=new ScrollView(this); contentScroll=scroll; scroll.setFillViewport(true); body=column(); body.setPadding(0,dp(3),0,dp(10)); scroll.addView(body);
        root.addView(scroll,new LinearLayout.LayoutParams(-1,0,1));
        if("courses".equals(page)) courses(); else if("selected".equals(page)) selected(); else if("settings".equals(page)) settings(); else home();
        LinearLayout nav=new LinearLayout(this); nav.setPadding(0,dp(6),0,dp(7));
        String[] pages={"home","courses","selected","settings"},names={"首页","课程","已选","设置"};
        for(int i=0;i<pages.length;i++) { final String target=pages[i]; nav.addView(button(names[i],page.equals(target),()->{page=target;render();}),new LinearLayout.LayoutParams(0,-2,1)); }
        root.addView(nav); setContentView(root); root.requestApplyInsets();
    }
    void home() {
        long beat=store.number("heartbeat",0), loop=store.number("loop_at",0), now=System.currentTimeMillis();
        boolean healthy=MonitorService.running && now-beat<180_000 && !store.flag("auth_needed",false) && store.text("error","").isEmpty();
        LinearLayout status=card("签到 / 签退监测");
        TextView state=text(healthy?"● 最近检查正常":MonitorService.running?"● 服务运行，检查状态需确认":"○ 监测未运行",20,healthy?GREEN:Color.rgb(177,111,28),true); state.setPadding(0,dp(10),0,0); status.addView(state);
        line(status,"最近检查："+Policy.format(beat)+"\n登录："+(store.flag("login_ok",false)&&!store.flag("auth_needed",false)?"已登录":"需要登录/验证码"));
        buttons(status,new String[]{"启动 / 恢复监测","刷新课程"},new Runnable[]{this::startMonitor,()->call("refresh",null)});
        line(status,"暂停报名不影响签到、签退。请允许后台运行。");
        LinearLayout enrollment=card("自动报名");
        int wanted=0; JSONArray rows=store.array("courses"); for(int i=0;i<rows.length();i++)if("want".equals(store.intent(Store.object(rows,i).optInt("id"))))wanted++;
        line(enrollment,store.text("enrollment_mode","普通监测 · 开抢前自动准备"));
        if(!store.text("last_rush_timing","").isEmpty())line(enrollment,store.text("last_rush_timing",""));
        line(enrollment,"自动报名："+(store.flag("auto_select",true)?"开启":"暂停")+" · 允许报名 "+wanted+" 门\n按分类缺口补选；待完成课程占名额，不通过倒扣 1 次。");
        buttons(enrollment,new String[]{store.flag("auto_select",true)?"暂停报名":"开启报名","查看 / 排除课程"},new Runnable[]{()->{store.put("auto_select",!store.flag("auto_select",true));render();},()->{page="courses";render();}});
        LinearLayout next=card("下一门已选课程"); JSONObject upcoming=null; long nearest=Long.MAX_VALUE;
        rows=store.array("selected"); for(int i=0;i<rows.length();i++){JSONObject row=Store.object(rows,i);long start=Policy.time(row.optString("course_start"));if(start>now&&start<nearest){nearest=start;upcoming=row;}}
        if(upcoming==null)line(next,"暂无即将开始的已选课程，请先登录并刷新。");
        else { final JSONObject row=upcoming;line(next,row.optString("name")+"\n开课："+Policy.format(nearest)+"\n提前提醒："+Policy.format(Policy.reminder(nearest))); next.addView(button("查看签到与签退",false,()->detail(row,true))); }
        if(!noticesAllowed()||!exactAllowed()||!store.text("error","").isEmpty()||store.flag("auth_needed",false)) {
            LinearLayout warning=card("需要你处理");
            if(!noticesAllowed())line(warning,"通知未授权：无法可靠显示课程、签到与开课提醒。");
            if(!exactAllowed())line(warning,"定时提醒未授权：开课前 15 分钟提醒可能延迟。");
            if(store.flag("auth_needed",false))line(warning,"请打开登录页处理学校登录或验证码。");
            if(!store.text("error","").isEmpty())line(warning,store.text("error",""));
            warning.addView(button("打开设置",false,()->{page="settings";render();}));
        }
    }
    void courses() {
        LinearLayout intro=card("可选课程"); line(intro,"课程结束后自动移出本页。可按课程类型和签到方式筛选；“不再报”仍禁止自动报名。");
        intro.addView(button(busy?"正在处理…":"刷新课程",false,()->call("refresh",null)));
        intro.addView(button("课程类型："+(categoryFilter.isEmpty()?"全部类型":categoryFilter),false,this::chooseCategory));
        LinearLayout tabs=new LinearLayout(this); String[] keys={"autonomous","ignore","all"},names={"自主签到","不再报","全部"};
        for(int i=0;i<keys.length;i++){final String k=keys[i];tabs.addView(button(names[i],filter.equals(k),()->{filter=k;render();}),new LinearLayout.LayoutParams(0,-2,1));} body.addView(tabs);
        EditText search=new EditText(this); search.setSingleLine(true); search.setTextSize(14); search.setHint("搜索课程名称 / 地点"); search.setText(query); body.addView(search);
        courseList=column();body.addView(courseList);fillCourses();
        search.addTextChangedListener(new TextWatcher(){ public void beforeTextChanged(CharSequence s,int a,int count,int after){} public void onTextChanged(CharSequence s,int start,int before,int count){query=s.toString();fillCourses();}public void afterTextChanged(Editable e){} });
    }
    void chooseCategory() {
        Set<String> categories=new TreeSet<>();JSONArray rows=store.array("courses");
        for(int i=0;i<rows.length();i++) {
            JSONObject row=Store.object(rows,i);
            if(!Policy.ended(row.optString("course_end"),System.currentTimeMillis()))categories.add(row.optString("category"));
        }
        String[] values=new String[categories.size()+1];values[0]="全部类型";int at=1;
        for(String value:categories)values[at++]=value.isEmpty()?"未分类":value;
        new AlertDialog.Builder(this).setTitle("按课程类型筛选").setItems(values,(d,n)->{
            categoryFilter=n==0?"":values[n];render();
        }).setNegativeButton("取消",null).show();
    }
    void fillCourses() {
        if(courseList==null)return; courseList.removeAllViews(); JSONArray rows=store.array("courses"); Set<Integer> chosen=chosenIds(); int count=0;
        LinearLayout original=body;body=courseList;
        for(int i=0;i<rows.length();i++) {
            JSONObject row=Store.object(rows,i);int id=row.optInt("id");String intent=store.intent(id);
            if(!Policy.visibleCourse(row.optString("course_end"),System.currentTimeMillis(),filter,intent,
                    row.optBoolean("autonomous_sign","自主签到".equals(row.optString("sign_method"))),categoryFilter,row.optString("category")))continue;
            if(!(row.optString("name")+row.optString("location")).toLowerCase(java.util.Locale.ROOT).contains(query.toLowerCase(java.util.Locale.ROOT)))continue;
            count++;courseCard(row,chosen.contains(id));
        }
        if(count==0){LinearLayout empty=card(null);line(empty,"暂无课程。首次使用请登录并刷新，或切换分类。");}
        body=original;
    }
    Set<Integer> chosenIds(){Set<Integer> ids=new HashSet<>();JSONArray a=store.array("selected");for(int i=0;i<a.length();i++)ids.add(Store.object(a,i).optInt("id"));return ids;}
    void courseCard(JSONObject row,boolean chosen) {
        int id=row.optInt("id");LinearLayout c=card(row.optString("name","未命名课程"));
        line(c,"#"+id+" · "+row.optString("category")+" · "+row.optString("location")+"\n开课："+row.optString("course_start")+"\n报名："+row.optString("select_start")+" 至 "+row.optString("select_end")+"\n名额："+row.optString("current_count","?")+" / "+row.optString("max_count","?")+" · "+row.optString("sign_method"));
        String intent=store.intent(id);String note=chosen?"已选":"want".equals(intent)?"允许自动报名":"已排除";
        line(c,note);
        if("want".equals(intent)&&!chosen){if(!row.optString("exclusion").isEmpty())line(c,"暂不报名："+row.optString("exclusion"));}
        if("want".equals(intent)&&!chosen&&!row.optString("quota_exclusion").isEmpty())line(c,"分类限制："+row.optString("quota_exclusion"));
        if(!row.optString("retry_note").isEmpty())line(c,row.optString("retry_note"));
        if(!store.state(id).isEmpty())line(c,store.state(id));
        if(chosen)c.addView(button("查看已选课程",false,()->detail(row,true)));
        else buttons(c,new String[]{"want".equals(intent)?"不再报":"重新允许","详情"},new Runnable[]{()->{store.intent(id,"want".equals(store.intent(id))?"ignore":"want");store.log("修改课程意向 #"+id);render();},()->detail(row,false)});
    }
    void selected() {
        LinearLayout intro=card("已选课程");line(intro,"学校考勤通过：+1；课程及签退窗口结束后，非通过状态统一按缺勤 −1。监测开启时约每 5 分钟复查，已通过课程也继续核对。");intro.addView(button("刷新已选课程",false,()->call("refresh_selected",null)));
        statisticsCard();
        displayedSelected=store.text("selected","[]");
        JSONArray rows=store.array("selected");if(rows.length()==0){line(card(null),"暂无已选课程，请登录后刷新。");return;}
        for(int i=0;i<rows.length();i++) {
            JSONObject row=Store.object(rows,i);LinearLayout c=card(row.optString("name"));JSONObject cfg=row.optJSONObject("sign_config");
            line(c,row.optString("category")+" · "+row.optString("outcome_label","待核对")+"\n上课："+row.optString("course_start")+" 至 "+row.optString("course_end")+"\n地点："+row.optString("location"));
            line(c,"学校考勤："+row.optString("school_attendance","待考勤")+(row.optBoolean("school_record_missing")?"（本次未返回，待核对）":"")+"\n考勤核对："+Policy.format(row.optLong("school_checked_at",0)));
            line(c,"签到记录："+(row.optBoolean("sign")?"提交成功":"未确认提交成功")+"\n签退记录："+(row.optBoolean("signout")?"提交成功":"未确认提交成功")+"\n最终计次以学校最新考勤为准。");
            if(cfg!=null)line(c,"签到窗口："+cfg.optString("signStartDate","未知")+" 至 "+cfg.optString("signEndDate","未知")+"\n签退窗口："+cfg.optString("signOutStartDate","未知")+" 至 "+cfg.optString("signOutEndDate","未知"));
            c.addView(button("详情 / 手动操作",false,()->detail(row,true)));
        }
    }
    String statisticValue(JSONObject row,String key) { return row.isNull(key)||!row.has(key)?"—":row.optString(key); }
    void statisticRow(LinearLayout table,String[] values,boolean heading,boolean met,int index) {
        LinearLayout row=new LinearLayout(this); row.setGravity(Gravity.CENTER_VERTICAL);
        row.setBackgroundColor(heading?GREEN:index%2==0?BG:Color.WHITE);
        int[] widths={100,55,55,55,65,65,150};
        for(int i=0;i<values.length;i++) {
            TextView cell=text(values[i],13,heading?Color.WHITE:met&&i==6?GREEN:INK,heading||i==6);
            cell.setGravity(i==0||i==6?Gravity.START:Gravity.CENTER);cell.setPadding(dp(8),dp(10),dp(8),dp(10));
            row.addView(cell,new LinearLayout.LayoutParams(dp(widths[i]),-2));
        }
        table.addView(row);
    }
    void statisticsCard() {
        LinearLayout c=card("分类进度");
        displayedStatistics=store.text("category_statistics","{}");
        JSONObject stats;
        try { stats=new JSONObject(displayedStatistics); } catch(Exception e) { stats=new JSONObject(); }
        if(!store.text("username","00000000").equals(stats.optString("username"))) {
            line(c,"登录后刷新，即可查看进度。");return;
        }
        line(c,"有效 = 通过 − 缺勤计次。课程及签退窗口结束后，非通过状态均按缺勤计；老师修改后重新计算。");
        if(!stats.optString("error").isEmpty())line(c,"刷新失败，暂缓报名。请重试。");
        JSONArray rows=stats.optJSONArray("rows");
        if(rows==null||rows.length()==0)line(c,"暂无分类要求，暂缓报名。");
        else for(int i=0;i<rows.length();i++) {
            JSONObject row=Store.object(rows,i);
            TextView heading=text(row.optString("category")+"  "+(row.optBoolean("known")?statisticValue(row,"effective"):"—")+" / "+statisticValue(row,"required"),16,INK,true);
            heading.setPadding(0,dp(16),0,0);c.addView(heading);
            line(c,"完成 "+statisticValue(row,"completed")+" · 缺勤扣 "+statisticValue(row,"failed")+" · 待完成 "+statisticValue(row,"pending")+(row.optInt("unknown")>0?" · 待核对 "+row.optInt("unknown"):"")+"\n"+row.optString("status"));
        }
        line(c,"更新："+Policy.format(store.number("statistics_at",0)));
    }
    void detail(JSONObject row,boolean chosen) {
        int id=row.optInt("id");String details="课程 #"+id+"\n"+row.optString("location")+"\n开课："+row.optString("course_start")+"\n报名开放："+row.optString("select_start")+"\n"+row.optString("sign_method")+"\n结束："+row.optString("course_end")+"\n"+row.optString("outcome_label","");
        String[] options=chosen?new String[]{"手动签到","手动签退","退课并禁止重报","仅查看详情"}:new String[]{"允许自动报名","不再自动报名","手动报名","仅查看详情"};
        new AlertDialog.Builder(this).setTitle(row.optString("name")).setItems(options,(d,n)-> {
            if(chosen&&n<3){String command=n==0?"sign":n==1?"signout":"drop";confirmOperation(command,id);}
            else if(!chosen&&n<2){store.intent(id,n==0?"want":"ignore");render();}
            else if(!chosen&&n==2)confirmOperation("select",id);
            else new AlertDialog.Builder(this).setTitle("课程详情").setMessage(details).setPositiveButton("关闭",null).show();
        }).setNegativeButton("关闭",null).show();
    }
    void confirmOperation(String command,int id) {
        new AlertDialog.Builder(this).setTitle("确认操作").setMessage(("drop".equals(command)?"退课":"select".equals(command)?"报名":"sign".equals(command)?"签到":"签退")+" · 课程 #"+id+"\n"+("drop".equals(command)?"同时禁止自动重报。":"select".equals(command)?"手动报名不受分类限额限制。":"请确认课程与签到要求。"))
                .setPositiveButton("确认提交",(d,n)->{JSONObject a=new JSONObject();try{a.put("id",id);}catch(Exception ignored){}call(command,a);}).setNegativeButton("取消",null).show();
    }
    void showById(int id){JSONArray rows=store.array("selected");for(int i=0;i<rows.length();i++){JSONObject row=Store.object(rows,i);if(row.optInt("id")==id){detail(row,true);return;}}}
    void settings() {
        LinearLayout account=card("账号与登录");line(account,"学号："+store.text("username","00000000")+"\n校区："+store.text("campus","北京")+"");account.addView(button("登录 / 处理验证码",true,()->startActivity(new Intent(this,LoginActivity.class))));
        account.addView(button("更改学号（需许可码）",false,()->startActivity(new Intent(this,LoginActivity.class).putExtra("new_account",true))));
        LinearLayout network=card("学校连接");
        String mode=store.text("network_mode","auto");
        line(network,"当前方式："+("direct".equals(mode)?"学校直连":"vpn".equals(mode)?"学校 VPN":"自动切换")+"\n"+store.text("network_status","尚未验证连接"));
        line(network,"自动模式下查询超时会尝试另一条连接；个人查询验证成功后才供后续操作使用。学校登录仍使用 VPN。重新连接只核对记录。");
        network.addView(button("重新连接并核对",true,()->call("reconnect",null)));
        network.addView(button("选择连接方式",false,()->new AlertDialog.Builder(this).setTitle("学校连接方式")
            .setItems(new String[]{"自动切换（推荐）","学校直连","学校 VPN"},(dialog,index)->{JSONObject a=new JSONObject();try{a.put("mode",new String[]{"auto","direct","vpn"}[index]);}catch(Exception ignored){}call("reconnect",a);}).setNegativeButton("取消",null).show()));
        LinearLayout permissions=card("后台与提醒权限");line(permissions,"通知："+(noticesAllowed()?"已允许":"未允许")+"\n准时提醒："+(exactAllowed()?"已允许":"未允许，可能延迟"));
        permissions.addView(button("允许通知",false,this::requestNotices));
        permissions.addView(button("允许闹钟和提醒",false,()->{if(Build.VERSION.SDK_INT>=31)startActivity(new Intent(Settings.ACTION_REQUEST_SCHEDULE_EXACT_ALARM,Uri.parse("package:"+getPackageName())));}));
        permissions.addView(button("打开应用系统设置",false,()->startActivity(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,Uri.parse("package:"+getPackageName())))));
        line(permissions,"荣耀手机：允许后台活动、关闭电池优化，并锁定多任务卡片。");
        LinearLayout automation=card("自动化控制");Switch select=new Switch(this);select.setText("默认自动报名（不含已排除课程）");select.setChecked(store.flag("auto_select",true));select.setOnCheckedChangeListener((v,on)->store.put("auto_select",on));automation.addView(select);
        line(automation,"暂停报名仍继续签到、签退；停止全部监测则都停止。");
        automation.addView(button("启动 / 恢复监测",true,this::startMonitor));
        automation.addView(button("停止全部监测",false,()->new AlertDialog.Builder(this).setTitle("停止全部监测？").setMessage("自动报名、签到、签退均停止；已安排的开课提醒保留。")
                .setPositiveButton("停止",(d,n)->{store.put("monitor_enabled",false);stopService(new Intent(this,MonitorService.class));render();}).setNegativeButton("取消",null).show()));
        LinearLayout records=card("运行记录");JSONArray logs=store.array("logs");if(logs.length()==0)line(records,"暂无记录。");for(int i=0;i<Math.min(30,logs.length());i++)line(records,logs.optString(i));
        line(card("版本与边界"),"版本 "+BuildConfig.VERSION_NAME+"\n普通监测每轮后等 60 秒，课程每小时刷新。开抢前 60 秒准备，开放后 60 秒最小间隔 1000 毫秒重试。");
    }
    boolean noticesAllowed(){return getSystemService(NotificationManager.class).areNotificationsEnabled();}
    boolean exactAllowed(){return Build.VERSION.SDK_INT<31||getSystemService(AlarmManager.class).canScheduleExactAlarms();}
    void requestNotices(){if(Build.VERSION.SDK_INT>=33&&checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)!=PackageManager.PERMISSION_GRANTED)requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS},7);else startActivity(new Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_APP_PACKAGE,getPackageName()));}
    void startMonitor() {
        if(!store.flag("login_ok",false)||store.flag("auth_needed",false)){startActivity(new Intent(this,LoginActivity.class));return;}
        if(!noticesAllowed())requestNotices();
        store.put("monitor_enabled",true);
        try{startForegroundService(new Intent(this,MonitorService.class));}
        catch(Exception e){store.put("monitor_enabled",false);new AlertDialog.Builder(this).setMessage("系统未允许启动后台服务，请保持 App 打开并检查权限。").setPositiveButton("确定",null).show();}
        render();
    }
    void call(String command,JSONObject args) {
        if(busy)return;
        if(!store.flag("login_ok",false)||store.flag("auth_needed",false)){startActivity(new Intent(this,LoginActivity.class));return;}
        busy=true;android.widget.Toast.makeText(this,"正在处理，请稍候…",android.widget.Toast.LENGTH_SHORT).show();
        work.execute(()->{JSONObject result=Engine.call(this,command,args);runOnUiThread(()->{if(isFinishing()||isDestroyed())return;busy=false;render();String msg=result.optString("message",result.optBoolean("ok")?"已刷新":"操作未完成");new AlertDialog.Builder(this).setTitle(result.optBoolean("ok")?"处理完成":"需要处理").setMessage(msg).setPositiveButton("确定",null).show();});});
    }
}
