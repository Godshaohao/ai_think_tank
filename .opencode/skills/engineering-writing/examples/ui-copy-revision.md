# UI 文案示例（虚构材料）

已知契约：READY 表示文件准备完成；NOT_EXECUTED 表示未运行检查；按钮仅启动检查。

修改前：
```html
<h1>资源质量治理</h1>
<p>READY</p><p>NOT_EXECUTED</p>
<button id="run" onclick="startCheck()">启动质量治理流程</button>
```
修改后：
```html
<h1>库文件检查</h1>
<p>文件已准备</p><p>尚未检查</p>
<button id="run" onclick="startCheck()">开始检查</button>
```
保持 id 与事件不变。真实模板若通过枚举渲染，应修改显示映射而非枚举值。若 READY 的真实含义不同，先核实，不套用本例。
