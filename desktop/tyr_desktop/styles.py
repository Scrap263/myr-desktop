"""Application theme and cross-platform Qt stylesheet."""
from __future__ import annotations

STYLESHEET = """
  QWidget { font-family: "Segoe UI", "DejaVu Sans", "Noto Sans", sans-serif; font-size: 13px; color: #233448; }
  QMainWindow { background: #f3f6fa; }
  QLabel#title { font-size: 28px; font-weight: 700; color: #152b42; }
  QLabel#muted { color: #5d6e82; font-size: 12px; }
  QLabel#sectionTitle { font-size: 13px; font-weight: 600; }
  QLabel#emptyTitle { font-size: 21px; font-weight: 600; color: #203d59; }
  QLabel#badge { color: #24644e; background: #e5f1eb; padding: 8px 13px; border-radius: 14px; font-size: 12px; }
  QLabel#warning { color: #805000; background: #fff3da; padding: 10px; border-radius: 6px; }
  QFrame#settingsPanel { background: #f5f8fc; border: 1px solid #dfe7ef; border-radius: 9px; }
  QFrame#detailPanel { background: #f5f8fc; border: 1px solid #e0e7ef; border-radius: 8px; }
  QFrame#detailPanel QTextEdit { background: transparent; border: 0; }
  QPushButton { min-height: 20px; padding: 8px 13px; border: 1px solid #ced8e3; border-radius: 6px; background: #fff; font-weight: 500; }
  QPushButton:hover { background: #eaf1fa; border-color: #9eb4cd; }
  QPushButton:pressed { background: #dce8f7; }
  QPushButton:disabled { background: #eef1f5; color: #8995a5; border-color: #e1e6ec; }
  QPushButton:focus { border: 2px solid #367cc4; padding: 7px 12px; }
  QPushButton#primary { background: #2468ad; color: white; border: 1px solid #2468ad; }
  QPushButton#primary:hover { background: #1b5794; }
  QPushButton#primary:disabled { background: #dde6ef; color: #687b91; border-color: #dde6ef; }
  QPushButton#primary:focus { border: 2px solid #112f50; }
  QPushButton#danger { color: #9c2b2b; border-color: #e4bcbc; background: #fff8f8; }
  QPushButton#danger:hover { background: #fdecec; border-color: #d69898; }
  QLineEdit { background: #fff; border: 1px solid #ced8e3; border-radius: 6px; padding: 9px; min-height: 18px; selection-background-color: #2468ad; }
  QLineEdit:focus { border: 2px solid #367cc4; padding: 8px; }
  QComboBox { background: #fff; border: 1px solid #ced8e3; border-radius: 5px; padding: 7px 10px; min-height: 18px; }
  QComboBox:focus { border: 2px solid #367cc4; padding: 6px 9px; }
  QComboBox QAbstractItemView { background: white; selection-background-color: #e4effb; selection-color: #163f67; }
  QTableWidget { background: white; alternate-background-color: #fafbfd; border: 1px solid #e0e7ef; border-radius: 6px; gridline-color: #edf1f6; selection-background-color: #e4effb; selection-color: #183e64; }
  QTableWidget::item { padding: 8px; border-bottom: 1px solid #edf1f6; }
  QTableWidget::item:selected { background: #e4effb; color: #183e64; }
  QHeaderView::section { background: #f5f8fc; color: #627185; padding: 10px 6px; border: 0; border-bottom: 1px solid #e0e7ef; font-size: 12px; font-weight: 500; }
  QListWidget { background: white; border: 1px solid #dbe3ec; border-radius: 6px; padding: 5px; }
  QListWidget::item { padding: 5px; border-radius: 4px; }
  QListWidget::item:selected { background: #e4effb; color: #183e64; }
  QTextEdit { border: 1px solid #dbe3ec; border-radius: 6px; padding: 5px; }
  QTabWidget::pane { border: 1px solid #dce4ee; border-radius: 10px; background: white; top: -1px; }
  QTabBar::tab { background: transparent; color: #627185; padding: 12px 20px; border-bottom: 3px solid transparent; margin-right: 8px; }
  QTabBar::tab:selected { color: #205e9d; border-bottom: 3px solid #2468ad; font-weight: 600; }
  QTabBar::tab:hover { color: #205e9d; background: #eaf1fa; }
  QCheckBox { spacing: 9px; padding-top: 6px; }
  QCheckBox::indicator { width: 18px; height: 18px; }
  QSplitter::handle { background: #fff; width: 12px; }
  QProgressBar { background: #dce8f5; border: 0; border-radius: 3px; }
  QProgressBar::chunk { background: #2468ad; border-radius: 3px; }
  QScrollBar:vertical { width: 12px; background: #f5f8fc; }
  QScrollBar::handle:vertical { background: #bac8d9; min-height: 28px; border-radius: 5px; }
"""


def configure_style(app) -> None:
    app.setStyle("Fusion")
    app.setStyleSheet(STYLESHEET)
