PALETTE = {
    "ink": "#182636",
    "muted": "#53677B",
    "accent": "#087C73",
    "border": "#D9E3EA",
    "paper": "#FFFFFF",
    "canvas": "#F1F5F8",
}

STYLE = """
* { font-family: 'Microsoft YaHei UI', 'Segoe UI', sans-serif; font-size: 13px; }
QMainWindow, QWidget#canvas, QScrollArea, QWidget#page { background: #F1F5F8; color: #182636; }
QWidget#sidebar { background: #112A36; }
QWidget#header { background: #FFFFFF; border-bottom: 1px solid #DCE6ED; }
QLabel { color: #182636; background: transparent; }
QLabel#brandMark { color: #F1FFFC; background: #197E75; border-radius: 9px;
    font: 700 17px 'Segoe UI'; padding: 3px; }
QLabel#brandTitle { color: #FFFFFF; font-size: 18px; font-weight: 700; }
QLabel#sidebarCaption { color: #8EACB5; font-size: 12px; }
QLabel#connection { color: #526879; background: #E9EFF2; border-radius: 12px;
    padding: 5px 11px; font-weight: 650; }
QLabel#connection[online="true"] { color: #076858; background: #DEF2EA; }
QLabel#connection[pending="true"] { color: #8B5916; background: #FFF1D7; }
QLabel#heading { font-size: 30px; font-weight: 700; color: #182636; }
QLabel#cardTitle { font-size: 16px; font-weight: 700; color: #1B2F3D; }
QLabel#muted { color: #526779; }
QLabel#small { color: #526779; font-size: 12px; }
QLabel#metric { font: 700 28px 'Segoe UI'; color: #146C65; }
QLabel#field { color: #334A5C; font-size: 12px; font-weight: 650; }
QLabel#resultHeader { color: #225549; font-weight: 700; }
QLabel#warn { color: #895C15; background: #FFF5DF; border: 1px solid #F3E1B9;
    padding: 9px 12px; border-radius: 7px; }
QLabel#footerStatus { color: #476578; font-size: 12px; }
QLabel#footerStatus[error="true"] { color: #AC352E; }
QFrame#card { background: #FFFFFF; border: 1px solid #DDE6EC; border-radius: 12px; }
QFrame#rule { background: #E5EDF2; border: none; max-height: 1px; min-height: 1px; }
QFrame#statusBar { background: #FFFFFF; border-top: 1px solid #DCE6ED; }
QPushButton { color: #2C4758; background: #FFFFFF; border: 1px solid #CEDCE5;
    border-radius: 7px; min-height: 31px; padding: 0 12px; font-weight: 650; }
QPushButton:hover { background: #F0F6F8; border-color: #99BDC1; }
QPushButton:pressed { background: #E0EDF0; }
QPushButton:disabled { color: #8394A0; border-color: #E0E8ED; background: #F1F4F6; }
QPushButton[variant="primary"] { background: #087C73; border-color: #087C73; color: #FFFFFF; }
QPushButton[variant="primary"]:hover { background: #096C65; border-color: #096C65; }
QPushButton[variant="primary"]:disabled { background: #DDE7E9; color: #789095; border-color: #DDE7E9; }
QPushButton[variant="danger"] { color: #A03E37; }
QPushButton[variant="nav"] { text-align: left; padding: 0 12px; color: #CDDEE3;
    border: none; background: transparent; min-height: 43px; font-size: 14px; }
QPushButton[variant="nav"]:hover { background: #1D3C48; color: white; }
QPushButton[variant="nav"]:checked { color: #EFFFF8; background: #21514F; }
QPushButton[variant="pin"] { border: 1px solid #D9E6EA; background: #F3F8FA;
    border-radius: 7px; color: #375164; padding: 0 3px; min-height: 37px; font: 650 12px 'Segoe UI'; }
QPushButton[variant="pin"]:hover { background: #DFEFED; border-color: #8AB7B2; }
QPushButton[variant="pin"][pinState="used"] { color: #0B5D53; background: #DFF2EA; border-color: #AED6CA; }
QPushButton[variant="pin"][pinState="reserved"] { color: #778491; background: #EBEEF2; border-color: #E0E5EB; }
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QPlainTextEdit { color: #223A4A;
    background: #F8FAFC; border: 1px solid #D7E3EB; border-radius: 6px; padding: 5px 8px;
    selection-background-color: #326D75; selection-color: white; min-height: 23px; }
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QPlainTextEdit:focus {
    border-color: #27968D; background: #FFFFFF; }
QLineEdit[readOnly="true"], QPlainTextEdit[readOnly="true"] { background: #F3F7FA; color: #375566; }
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled { color: #8CA0AE; }
QComboBox QAbstractItemView { background: #FFFFFF; color: #223A4A; selection-background-color: #D8EFEB;
    selection-color: #194742; border: 1px solid #D7E3EB; outline: 0; }
QTabWidget::pane { background: transparent; border: none; top: -1px; }
QTabBar::tab { background: #E7EEF2; color: #456171; border-radius: 6px; margin: 0 5px 7px 0; padding: 7px 11px; }
QTabBar::tab:selected { background: #D7ECE8; color: #115D53; font-weight: 700; }
QTabBar::tab:hover:!selected { background: #DFE9ED; }
QTableView { background: #FFFFFF; alternate-background-color: #F6FAFB; color: #223A4A;
    border: 1px solid #DDE6EC; border-radius: 7px; gridline-color: #E7EEF2;
    selection-background-color: #D9EFEB; selection-color: #164F48; }
QHeaderView::section { color: #425E70; font-weight: 650; background: #EAF2F5;
    border: none; border-bottom: 1px solid #DDE6EC; padding: 5px 6px; }
QCheckBox { color: #334A5C; spacing: 7px; }
QCheckBox::indicator { background: #FFFFFF; border: 1px solid #A9BECA; width: 15px; height: 15px; border-radius: 4px; }
QCheckBox::indicator:checked { background: #198477; border: 3px solid #A5DAD0; width: 11px; height: 11px; }
QScrollArea { border: none; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: #B6CBD4; min-height: 28px; border-radius: 3px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QToolTip { color: #E6F2F3; border: 1px solid #4A626C; background: #173847; padding: 6px; }
"""
