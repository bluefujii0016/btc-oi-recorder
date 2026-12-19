"""取引所の公開データ（板・約定・価格・1分足）を読んで残すための部品。

読むだけ。発注・認証・口座への操作は一切しない。
取引所ごとの違いは reader（hellotrade.py など）に閉じ込め、保存と集計は共通にする。
新しい取引所を足すときは、base.Reader を継承した reader を1つ書いて READERS に登録する。
"""
from .hellotrade import HelloTradeReader

READERS = {"hellotrade": HelloTradeReader}
