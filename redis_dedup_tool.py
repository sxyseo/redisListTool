import sys
import time
import json
import os
from PySide6.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout,
                               QLabel, QLineEdit, QSpinBox, QPushButton, QTextEdit,
                               QProgressBar, QFormLayout, QMessageBox, QFileDialog)
from PySide6.QtCore import QThread, Signal
import redis

class RedisDedupWorker(QThread):
    log_signal = Signal(str)
    progress_signal = Signal(int)
    finished_signal = Signal(bool, str)

    def __init__(self, host, port, password, db, key):
        super().__init__()
        self.host = host
        self.port = port
        self.password = password
        self.db = db
        self.key = key

    def run(self):
        try:
            self.log_signal.emit(f"正在连接 Redis: {self.host}:{self.port} DB:{self.db}...")
            client = redis.Redis(
                host=self.host,
                port=self.port,
                password=self.password if self.password else None,
                db=self.db,
                decode_responses=True # 假设List中的数据是字符串，便于Python处理
            )
            
            # 1. 检查 Key 是否存在且为 List
            if not client.exists(self.key):
                self.finished_signal.emit(False, f"Key '{self.key}' 不存在。")
                return
            
            key_type = client.type(self.key)
            if key_type != 'list':
                self.finished_signal.emit(False, f"Key '{self.key}' 不是 List 类型 (当前类型: {key_type})。")
                return

            timestamp = int(time.time())
            backup_key = f"{self.key}:backup:{timestamp}"
            temp_key = f"{self.key}:temp:{timestamp}"

            # 2. 隔离原数据 (O(1) 原子操作)
            # 这样新写入的数据会进入一个新的 self.key，旧数据被安全隔离在 backup_key
            self.log_signal.emit(f"步骤1: 备份原 List 到: {backup_key}")
            client.rename(self.key, backup_key)

            # 3. 读取所有数据
            self.log_signal.emit("步骤2: 正在读取全部数据...")
            data = client.lrange(backup_key, 0, -1)
            original_len = len(data)
            self.log_signal.emit(f"共读取到 {original_len} 条数据。")

            # 4. 内存去重并保持顺序
            self.log_signal.emit("步骤3: 正在进行内存去重处理...")
            # 利用 Python 3.7+ 字典保持插入顺序的特性进行去重，时间复杂度 O(N)
            deduped_data = list(dict.fromkeys(data))
            new_len = len(deduped_data)
            self.log_signal.emit(f"去重完成，剩余 {new_len} 条数据 (去除了 {original_len - new_len} 条重复数据)。")

            # 5. 写入临时 Key (使用 Pipeline 提高网络传输效率)
            self.log_signal.emit(f"步骤4: 正在写入去重后的数据到临时 Key: {temp_key}")
            pipeline = client.pipeline()
            chunk_size = 1000
            for i in range(0, new_len, chunk_size):
                chunk = deduped_data[i:i+chunk_size]
                if chunk:
                    pipeline.rpush(temp_key, *chunk)
                # 更新进度条 (按 90% 算，最后 10% 留给 Lua 合并)
                progress = int(((i + chunk_size) / new_len) * 90) if new_len > 0 else 90
                self.progress_signal.emit(min(progress, 90))
            pipeline.execute()

            # 6. 原子合并 (处理在上述处理期间，业务端持续写入到原 Key 的新数据)
            self.log_signal.emit("步骤5: 正在同步处理期间的新增数据并执行原子替换...")
            
            # Lua 脚本说明：
            # 1. 获取在这段时间内，新插入到 orig_key 的数据
            # 2. 将这些新数据追加到我们去重好的 temp_key 尾部
            # 3. 删除当前的 orig_key（仅包含增量数据）
            # 4. 将完整的 temp_key 重命名回 orig_key
            lua_script = """
            local orig_key = KEYS[1]
            local temp_key = KEYS[2]
            
            local new_items = redis.call('LRANGE', orig_key, 0, -1)
            
            if #new_items > 0 then
                -- 将新数据逐条追加到 temp_key (Lua 中通过循环处理避免 unpack 参数过多导致崩溃)
                for i=1, #new_items do
                    redis.call('RPUSH', temp_key, new_items[i])
                end
                redis.call('DEL', orig_key)
            end
            
            redis.call('RENAME', temp_key, orig_key)
            return #new_items
            """
            script = client.register_script(lua_script)
            new_added_count = script(keys=[self.key, temp_key])
            
            self.progress_signal.emit(100)
            self.log_signal.emit(f"数据替换完成！处理期间新增了 {new_added_count} 条数据，已成功追加到末尾。")
            self.finished_signal.emit(True, f"去重圆满完成！(原 {original_len} -> 现 {new_len})")

        except Exception as e:
            self.finished_signal.emit(False, f"发生错误: {str(e)}")

class MainWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.current_project_file = None
        self.update_title()
        self.resize(550, 650)
        self.setup_ui()

    def update_title(self):
        base_title = "Redis List 生产级去重工具"
        if self.current_project_file:
            self.setWindowTitle(f"{base_title} - [{os.path.basename(self.current_project_file)}]")
        else:
            self.setWindowTitle(f"{base_title} - [未命名工程]")

    def setup_ui(self):
        layout = QVBoxLayout(self)

        # 顶部工具栏 (工程管理)
        toolbar_layout = QHBoxLayout()
        
        self.btn_new = QPushButton("新建工程")
        self.btn_new.clicked.connect(self.new_project)
        toolbar_layout.addWidget(self.btn_new)
        
        self.btn_open = QPushButton("打开工程")
        self.btn_open.clicked.connect(self.open_project)
        toolbar_layout.addWidget(self.btn_open)
        
        self.btn_save = QPushButton("保存工程")
        self.btn_save.clicked.connect(self.save_project)
        toolbar_layout.addWidget(self.btn_save)

        layout.addLayout(toolbar_layout)

        # 表单布局
        form_layout = QFormLayout()
        
        self.host_input = QLineEdit("127.0.0.1")
        form_layout.addRow("Redis IP:", self.host_input)
        
        self.port_input = QSpinBox()
        self.port_input.setRange(1, 65535)
        self.port_input.setValue(6379)
        form_layout.addRow("端口 (Port):", self.port_input)
        
        self.pwd_input = QLineEdit()
        self.pwd_input.setEchoMode(QLineEdit.Password)
        self.pwd_input.setPlaceholderText("无密码请留空")
        form_layout.addRow("密码 (Password):", self.pwd_input)
        
        self.db_input = QSpinBox()
        self.db_input.setRange(0, 15)
        self.db_input.setValue(0)
        form_layout.addRow("数据库 (DB 0-15):", self.db_input)
        
        self.key_input = QLineEdit()
        self.key_input.setPlaceholderText("输入要处理的 List Key")
        form_layout.addRow("List Key:", self.key_input)
        
        layout.addLayout(form_layout)

        # 进度条
        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        # 日志输出
        self.log_output = QTextEdit()
        self.log_output.setReadOnly(True)
        self.log_output.setStyleSheet("background-color: #1e1e1e; color: #00ff00; font-family: Consolas;")
        layout.addWidget(self.log_output)

        # 按钮
        self.start_btn = QPushButton("开始去重")
        self.start_btn.setFixedHeight(45)
        self.start_btn.setStyleSheet("font-weight: bold; font-size: 14px;")
        self.start_btn.clicked.connect(self.start_processing)
        layout.addWidget(self.start_btn)

    def log(self, message):
        self.log_output.append(f"[{time.strftime('%H:%M:%S')}] {message}")
        self.log_output.verticalScrollBar().setValue(self.log_output.verticalScrollBar().maximum())

    def new_project(self):
        self.current_project_file = None
        self.host_input.setText("127.0.0.1")
        self.port_input.setValue(6379)
        self.pwd_input.clear()
        self.db_input.setValue(0)
        self.key_input.clear()
        self.log_output.clear()
        self.progress_bar.setValue(0)
        self.update_title()
        self.log("已新建空白工程。")

    def open_project(self):
        file_path, _ = QFileDialog.getOpenFileName(self, "打开工程", "", "JSON Files (*.json);;All Files (*)")
        if file_path:
            try:
                with open(file_path, 'r', encoding='utf-8') as f:
                    config = json.load(f)
                
                self.host_input.setText(config.get("host", "127.0.0.1"))
                self.port_input.setValue(config.get("port", 6379))
                self.pwd_input.setText(config.get("password", ""))
                self.db_input.setValue(config.get("db", 0))
                self.key_input.setText(config.get("key", ""))
                
                self.current_project_file = file_path
                self.update_title()
                self.log_output.clear()
                self.progress_bar.setValue(0)
                self.log(f"成功加载工程配置: {file_path}")
            except Exception as e:
                QMessageBox.critical(self, "错误", f"无法读取工程文件: {str(e)}")

    def save_project(self):
        if not self.current_project_file:
            file_path, _ = QFileDialog.getSaveFileName(self, "保存工程", "", "JSON Files (*.json);;All Files (*)")
            if not file_path:
                return
            self.current_project_file = file_path

        config = {
            "host": self.host_input.text().strip(),
            "port": self.port_input.value(),
            "password": self.pwd_input.text(),
            "db": self.db_input.value(),
            "key": self.key_input.text().strip()
        }

        try:
            with open(self.current_project_file, 'w', encoding='utf-8') as f:
                json.dump(config, f, indent=4, ensure_ascii=False)
            self.update_title()
            self.log(f"工程配置已保存至: {self.current_project_file}")
            QMessageBox.information(self, "成功", "工程保存成功！")
        except Exception as e:
            QMessageBox.critical(self, "错误", f"保存工程失败: {str(e)}")

    def start_processing(self):
        key = self.key_input.text().strip()
        if not key:
            QMessageBox.warning(self, "错误", "请输入 List Key！")
            return

        self.start_btn.setEnabled(False)
        self.progress_bar.setValue(0)
        self.log_output.clear()
        self.log("初始化任务...")

        self.worker = RedisDedupWorker(
            host=self.host_input.text().strip(),
            port=self.port_input.value(),
            password=self.pwd_input.text(),
            db=self.db_input.value(),
            key=key
        )
        self.worker.log_signal.connect(self.log)
        self.worker.progress_signal.connect(self.progress_bar.setValue)
        self.worker.finished_signal.connect(self.on_finished)
        self.worker.start()

    def on_finished(self, success, message):
        self.start_btn.setEnabled(True)
        if success:
            self.log(f"成功: {message}")
            QMessageBox.information(self, "完成", message)
        else:
            self.log(f"失败: {message}")
            QMessageBox.critical(self, "错误", message)

if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())