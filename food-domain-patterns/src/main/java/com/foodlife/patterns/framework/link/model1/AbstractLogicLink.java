/*
 * SPDX-License-Identifier: Apache-2.0
 * Original author: Fuzhengwei bugstack.cn @小傅哥
 * Adapted from xfg-wrench 3.0.0 for Food Life Agent Platform.
 */
package com.foodlife.patterns.framework.link.model1;

public abstract class AbstractLogicLink<T, D, R> implements ILogicLink<T, D, R> {

    private ILogicLink<T, D, R> next;

    @Override
    public ILogicLink<T, D, R> next() {
        return next;
    }

    @Override
    public ILogicLink<T, D, R> appendNext(ILogicLink<T, D, R> next) {
        this.next = next;
        return next;
    }

    protected R next(T requestParameter, D dynamicContext) throws Exception {
        return next.apply(requestParameter, dynamicContext);
    }
}
