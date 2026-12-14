package cn.autoboya.mobile;

import java.time.LocalDateTime;
import java.time.ZoneId;
import java.time.format.DateTimeFormatter;

/** Pure decision rules, also exercised without a phone or network. */
public final class Policy {
    public static final ZoneId SCHOOL_ZONE = ZoneId.of("Asia/Shanghai");
    public static long time(String value) {
        try {
            return LocalDateTime.parse(value.substring(0, 19).replace('T', ' '),
                    DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss")).atZone(SCHOOL_ZONE).toInstant().toEpochMilli();
        } catch (Exception e) { return 0; }
    }
    public static String format(long ms) {
        if (ms <= 0) return "时间未知";
        return java.time.Instant.ofEpochMilli(ms).atZone(SCHOOL_ZONE).format(DateTimeFormatter.ofPattern("MM-dd HH:mm"));
    }
    public static long reminder(long start) { return start <= 0 ? 0 : start - 15 * 60_000L; }
    public static boolean ended(String end,long now) { long stamp=time(end);return stamp>0&&now>=stamp; }
    public static boolean visibleCourse(String end,long now,String filter,String intent,boolean autonomous,String categoryFilter,String category) {
        if(ended(end,now))return false;
        if("ignore".equals(filter)&&!"ignore".equals(intent))return false;
        if("autonomous".equals(filter)&&!autonomous)return false;
        return categoryFilter.isEmpty()||categoryFilter.equals(category.isEmpty()?"未分类":category);
    }
    private Policy() {}
}
