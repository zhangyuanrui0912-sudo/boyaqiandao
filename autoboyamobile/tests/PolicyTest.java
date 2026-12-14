package cn.autoboya.mobile;

public final class PolicyTest {
    private static void check(boolean v,String name) { if(!v)throw new AssertionError(name); }
    public static void main(String[] args) {
        long start=Policy.time("2026-10-10 15:00:00");
        check(start>0,"school time parse");
        check(Policy.reminder(start)==start-900_000,"15 minute reminder");
        check(Policy.time("bad")==0,"unknown time");
        check(Policy.format(start).endsWith("15:00"),"school timezone");
        check(!Policy.ended("2026-10-10 15:00:00",start-1),"visible before end");
        check(Policy.ended("2026-10-10 15:00:00",start),"hidden at end");
        check(!Policy.ended("",start),"unknown end does not delete");
        check(Policy.visibleCourse("",start,"autonomous","ignore",true,"美育","美育"),"autonomous includes ignored with label");
        check(!Policy.visibleCourse("",start,"autonomous","want",false,"","美育"),"exclude conventional sign");
        check(!Policy.visibleCourse("",start,"ignore","want",true,"","美育"),"ignore filter");
        check(!Policy.visibleCourse("",start,"all","want",true,"德育","美育"),"category intersection");
        check(Policy.visibleCourse("",start,"all","want",false,"未分类",""),"uncategorized option");
        check(!Policy.visibleCourse("2026-10-10 15:00:00",start,"all","want",true,"","美育"),"all still hides ended");
        System.out.println("13 reminder/timezone/course-filter checks passed");
    }
}
