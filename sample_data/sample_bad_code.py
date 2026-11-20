import os,sys
def  calculate_total( items ):
    result=[]
    for item in items:
        if item>0:
            result.append(item*2)
    total=0
    for r in result:
        total=total+r
    return total
class Shop :
    def __init__(self,name):
        self.name=name
    def names(self,people):
        out=[]
        for p in people:
            out.append(p.upper())
        return out
