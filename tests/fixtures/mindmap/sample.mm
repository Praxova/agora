<map version="freeplane 1.9.13">
<node TEXT="Project Plan" FOLDED="false">
<edge COLOR="#808080"/>
<node TEXT="Deployment">
<icon BUILTIN="button_ok"/>
<node TEXT="CI pipeline">
<richcontent TYPE="NOTE">
<html><head/><body><p>Run tests on every push</p></body></html>
</richcontent>
</node>
<node TEXT="Rollback plan"/>
</node>
<node FOLDED="true">
<richcontent TYPE="NODE">
<html><head/><body><p>Testing <b>strategy</b></p></body></html>
</richcontent>
<font NAME="SansSerif" SIZE="12"/>
<node TEXT="Unit tests"/>
<node TEXT="E2E tests">
<arrowlink DESTINATION="ID_123"/>
</node>
</node>
<cloud/>
</node>
</map>
