package cn.autoboya.mobile;

import android.content.Context;

/** Public platform adapter called by the embedded, unchanged Python core. */
public final class Bridge {
    private final Context context;
    private final Store store;
    public Bridge(Context context) { this.context=context.getApplicationContext(); store=new Store(this.context); }
    public String text(String name,String fallback) { return store.text(name,fallback); }
    public boolean flag(String name,boolean fallback) { return store.flag(name,fallback); }
    public void put(String name,String value) { store.put(name,value); }
    public void put(String name,boolean value) { store.put(name,value); }
    public void put(String name,long value) { store.put(name,value); }
    public String intent(int id) { return store.intent(id); }
    public void ignore(int id) { store.intent(id,"ignore"); }
    public void state(int id,String value) { store.state(id,value); }
    public String state(int id) { return store.state(id); }
    public void saveSecure(String name,String value) throws Exception { store.saveSecure(name,value); }
    public String loadSecure(String name) throws Exception { return store.loadSecure(name); }
    public void log(String value) { store.log(value); }
    public void scheduleReminders(String selected) { Reminders.schedule(context,selected); }
    public void emit(String kind,String title,String message,int id) { Notices.emit(context,kind,title,message,id); }
}
